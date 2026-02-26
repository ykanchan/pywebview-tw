"""
S3 Sync Manager for TiddlyWiki Bags & Recipes

Manages all S3 operations for the bags-and-recipes architecture.

S3 key patterns:
    bags/{bag_id}/tiddlers/{title_hash}.json   - Individual tiddler
    bags/{bag_id}/metadata.json                - Bag metadata
    recipes/{recipe_id}.json                   - Recipe definition
    recipes/{recipe_id}/wiki.html              - Baked wiki HTML
    registry.json                              - Global registry
"""

import hashlib
import json
from datetime import datetime
from typing import Optional

import boto3
from botocore.exceptions import ClientError, EndpointConnectionError, NoCredentialsError


class S3SyncError(Exception):
    """Base exception for S3 sync errors."""
    pass


class NetworkError(S3SyncError):
    """Network connectivity error."""
    pass


class AuthenticationError(S3SyncError):
    """Authentication/credentials error."""
    pass


class ConfigurationError(S3SyncError):
    """S3 configuration error (bucket not found, etc.)."""
    pass


class S3SyncManager:
    """Manages all S3 operations for bags and recipes."""

    def __init__(
        self, access_key: str, secret_key: str, bucket: str, region: str = "us-east-1"
    ):
        self.bucket = bucket
        self.region = region

        self._client = boto3.client(
            "s3",
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region,
        )

    @staticmethod
    def title_to_hash(title: str) -> str:
        """Convert tiddler title to SHA256 hash for S3 key."""
        return hashlib.sha256(title.encode("utf-8")).hexdigest()

    def _handle_client_error(self, error: ClientError, operation: str):
        """Convert boto3 ClientError to appropriate exception."""
        error_code = error.response.get("Error", {}).get("Code", "")
        error_message = error.response.get("Error", {}).get("Message", str(error))

        if error_code in ["InvalidAccessKeyId", "SignatureDoesNotMatch", "AccessDenied"]:
            raise AuthenticationError(
                f"Authentication failed during {operation}: {error_message}"
            )
        elif error_code in ["NoSuchBucket"]:
            raise ConfigurationError(f"Bucket '{self.bucket}' not found")
        elif error_code == "NoSuchKey":
            return None
        else:
            raise S3SyncError(f"S3 error during {operation}: {error_message}")

    def _handle_connection_error(self):
        raise NetworkError("Unable to connect to S3. Check your network connection.")

    # =========================================================================
    # Connection Test
    # =========================================================================

    def test_connection(self) -> dict:
        """Test S3 connectivity and permissions."""
        try:
            self._client.list_objects_v2(Bucket=self.bucket, MaxKeys=1)
            self._client.head_bucket(Bucket=self.bucket)
            return {"success": True, "message": "Connection successful"}
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, "connection test")

    # =========================================================================
    # Bag Tiddler Operations
    # =========================================================================

    def _get_tiddler_key(self, bag_id: str, title_hash: str) -> str:
        return f"bags/{bag_id}/tiddlers/{title_hash}.json"

    def upload_tiddler(self, bag_id: str, title: str, tiddler_json: str) -> str:
        """Upload a tiddler to a bag on S3.

        Returns:
            ETag of the uploaded object
        """
        title_hash = self.title_to_hash(title)
        s3_key = self._get_tiddler_key(bag_id, title_hash)

        try:
            tiddler_data = json.loads(tiddler_json)
            modified = tiddler_data.get("modified", "")
        except json.JSONDecodeError:
            modified = ""

        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=tiddler_json.encode("utf-8"),
                ContentType="application/json",
                Metadata={
                    "title": title[:256],
                    "modified": modified,
                    "title-hash": title_hash,
                },
            )
            return response.get("ETag", "").strip('"')

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"upload tiddler '{title}' to bag '{bag_id}'")

    def download_tiddler(self, bag_id: str, title_hash: str) -> Optional[dict]:
        """Download a tiddler from a bag on S3.

        Returns:
            dict with tiddler_data, tiddler_json, and etag, or None if not found
        """
        s3_key = self._get_tiddler_key(bag_id, title_hash)

        try:
            response = self._client.get_object(Bucket=self.bucket, Key=s3_key)
            body = response["Body"].read().decode("utf-8")
            etag = response.get("ETag", "").strip('"')

            return {
                "tiddler_data": json.loads(body),
                "tiddler_json": body,
                "etag": etag,
            }

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            self._handle_client_error(e, f"download tiddler {title_hash} from bag '{bag_id}'")

    def delete_tiddler(self, bag_id: str, title_hash: str) -> bool:
        """Delete a tiddler from a bag on S3."""
        s3_key = self._get_tiddler_key(bag_id, title_hash)

        try:
            self._client.delete_object(Bucket=self.bucket, Key=s3_key)
            return True
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"delete tiddler {title_hash} from bag '{bag_id}'")

    def list_objects_with_etags(self, bag_id: str) -> dict:
        """List all tiddlers in a bag with their ETags.

        Returns:
            dict mapping title_hash to etag: {title_hash: etag, ...}
        """
        prefix = f"bags/{bag_id}/tiddlers/"
        result = {}

        try:
            paginator = self._client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=self.bucket, Prefix=prefix)

            for page in pages:
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    etag = obj["ETag"].strip('"')
                    if key.endswith(".json"):
                        title_hash = key.split("/")[-1].replace(".json", "")
                        result[title_hash] = etag

            return result

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"list tiddlers in bag '{bag_id}'")

    def get_object_etag(self, bag_id: str, title_hash: str) -> Optional[str]:
        """Get ETag of a specific tiddler without downloading content."""
        s3_key = self._get_tiddler_key(bag_id, title_hash)

        try:
            response = self._client.head_object(Bucket=self.bucket, Key=s3_key)
            return response.get("ETag", "").strip('"')
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "404":
                return None
            self._handle_client_error(e, f"get etag for {title_hash} in bag '{bag_id}'")

    def batch_download_tiddlers(self, bag_id: str, title_hashes: list) -> list:
        """Download multiple tiddlers from a bag."""
        results = []
        for title_hash in title_hashes:
            tiddler = self.download_tiddler(bag_id, title_hash)
            if tiddler:
                tiddler["title_hash"] = title_hash
                results.append(tiddler)
        return results

    def bag_exists_in_s3(self, bag_id: str) -> bool:
        """Check if a bag has any tiddlers in S3."""
        prefix = f"bags/{bag_id}/tiddlers/"
        try:
            response = self._client.list_objects_v2(
                Bucket=self.bucket, Prefix=prefix, MaxKeys=1
            )
            return response.get("KeyCount", 0) > 0
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"check bag existence '{bag_id}'")

    # =========================================================================
    # Bag Metadata Operations
    # =========================================================================

    def upload_bag_metadata(self, bag_id: str, metadata: dict) -> str:
        """Upload bag metadata to S3."""
        s3_key = f"bags/{bag_id}/metadata.json"
        body = json.dumps(metadata, indent=2, ensure_ascii=False)

        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=body.encode("utf-8"),
                ContentType="application/json",
            )
            return response.get("ETag", "").strip('"')
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"upload metadata for bag '{bag_id}'")

    def download_bag_metadata(self, bag_id: str) -> Optional[dict]:
        """Download bag metadata from S3."""
        s3_key = f"bags/{bag_id}/metadata.json"

        try:
            response = self._client.get_object(Bucket=self.bucket, Key=s3_key)
            body = response["Body"].read().decode("utf-8")
            return json.loads(body)
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            self._handle_client_error(e, f"download metadata for bag '{bag_id}'")

    def delete_bag(self, bag_id: str) -> dict:
        """Delete all objects under a bag prefix."""
        prefix = f"bags/{bag_id}/"
        deleted_count = 0

        try:
            paginator = self._client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=self.bucket, Prefix=prefix)

            for page in pages:
                objects_to_delete = [
                    {"Key": obj["Key"]} for obj in page.get("Contents", [])
                ]
                if objects_to_delete:
                    self._client.delete_objects(
                        Bucket=self.bucket, Delete={"Objects": objects_to_delete}
                    )
                    deleted_count += len(objects_to_delete)

            return {"success": True, "deleted_count": deleted_count}

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"delete bag '{bag_id}'")

    # =========================================================================
    # Recipe Operations
    # =========================================================================

    def upload_recipe(self, recipe_id: str, recipe_data: dict) -> str:
        """Upload recipe definition to S3."""
        s3_key = f"recipes/{recipe_id}.json"
        body = json.dumps(recipe_data, indent=2, ensure_ascii=False)

        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=body.encode("utf-8"),
                ContentType="application/json",
            )
            return response.get("ETag", "").strip('"')
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"upload recipe '{recipe_id}'")

    def download_recipe(self, recipe_id: str) -> Optional[dict]:
        """Download recipe definition from S3."""
        s3_key = f"recipes/{recipe_id}.json"

        try:
            response = self._client.get_object(Bucket=self.bucket, Key=s3_key)
            body = response["Body"].read().decode("utf-8")
            return json.loads(body)
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            self._handle_client_error(e, f"download recipe '{recipe_id}'")

    def delete_recipe_data(self, recipe_id: str) -> dict:
        """Delete recipe JSON and baked HTML from S3."""
        deleted_count = 0

        keys_to_delete = [
            f"recipes/{recipe_id}.json",
            f"recipes/{recipe_id}/wiki.html",
        ]

        try:
            objects = [{"Key": key} for key in keys_to_delete]
            self._client.delete_objects(
                Bucket=self.bucket, Delete={"Objects": objects}
            )
            deleted_count = len(objects)
            return {"success": True, "deleted_count": deleted_count}

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"delete recipe data '{recipe_id}'")

    def list_all_recipes(self) -> list[str]:
        """List all recipe IDs by scanning the recipes/ prefix."""
        prefix = "recipes/"
        recipe_ids = []

        try:
            paginator = self._client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=self.bucket, Prefix=prefix)

            for page in pages:
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    # Only match recipes/{id}.json, not recipes/{id}/wiki.html
                    if key.endswith(".json") and key.count("/") == 1:
                        recipe_id = key.replace("recipes/", "").replace(".json", "")
                        recipe_ids.append(recipe_id)

            return recipe_ids

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, "list recipes")

    # =========================================================================
    # Baked HTML Operations (per recipe)
    # =========================================================================

    def upload_recipe_html(self, recipe_id: str, html_content: str) -> str:
        """Upload baked wiki HTML for a recipe."""
        s3_key = f"recipes/{recipe_id}/wiki.html"

        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=html_content.encode("utf-8"),
                ContentType="text/html",
                Metadata={
                    "recipe_id": recipe_id,
                    "updated_at": datetime.utcnow().isoformat() + "Z",
                },
            )
            etag = response.get("ETag", "").strip('"')
            print(f"[S3SyncManager] Uploaded recipe HTML for {recipe_id}, ETag: {etag}")
            return etag

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"upload recipe HTML for '{recipe_id}'")

    def download_recipe_html(self, recipe_id: str) -> Optional[dict]:
        """Download baked wiki HTML for a recipe."""
        s3_key = f"recipes/{recipe_id}/wiki.html"

        try:
            response = self._client.get_object(Bucket=self.bucket, Key=s3_key)
            html_content = response["Body"].read().decode("utf-8")
            etag = response.get("ETag", "").strip('"')

            print(
                f"[S3SyncManager] Downloaded recipe HTML for {recipe_id}, "
                f"size: {len(html_content)} bytes"
            )
            return {"html_content": html_content, "etag": etag}

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            self._handle_client_error(e, f"download recipe HTML for '{recipe_id}'")

    def recipe_html_exists(self, recipe_id: str) -> bool:
        """Check if baked HTML exists for a recipe."""
        s3_key = f"recipes/{recipe_id}/wiki.html"

        try:
            self._client.head_object(Bucket=self.bucket, Key=s3_key)
            return True
        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "404":
                return False
            self._handle_client_error(e, f"check recipe HTML for '{recipe_id}'")

    # =========================================================================
    # Registry Operations
    # =========================================================================

    def get_registry(self) -> Optional[dict]:
        """Download registry.json from S3."""
        try:
            response = self._client.get_object(Bucket=self.bucket, Key="registry.json")
            body = response["Body"].read().decode("utf-8")
            etag = response.get("ETag", "").strip('"')
            return {"registry": json.loads(body), "etag": etag}

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            self._handle_client_error(e, "get registry")

    def put_registry(self, registry: dict) -> str:
        """Upload registry.json to S3."""
        registry_json = json.dumps(registry, indent=2, ensure_ascii=False)

        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key="registry.json",
                Body=registry_json.encode("utf-8"),
                ContentType="application/json",
                Metadata={"updated_at": datetime.utcnow().isoformat() + "Z"},
            )
            return response.get("ETag", "").strip('"')

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, "put registry")

    # =========================================================================
    # Version History (per bag)
    # =========================================================================

    def has_delete_marker(self, bag_id: str, title_hash: str) -> bool:
        """Check if the latest version of a tiddler is a delete marker."""
        s3_key = self._get_tiddler_key(bag_id, title_hash)

        try:
            response = self._client.list_object_versions(
                Bucket=self.bucket, Prefix=s3_key, MaxKeys=1
            )

            for marker in response.get("DeleteMarkers", []):
                if marker["Key"] == s3_key and marker.get("IsLatest", False):
                    print(f"[S3SyncManager] Found delete marker for {title_hash} in bag '{bag_id}'")
                    return True

            for version in response.get("Versions", []):
                if version["Key"] == s3_key and version.get("IsLatest", False):
                    return False

            return False

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code == "NoSuchKey":
                return False
            self._handle_client_error(e, f"check delete marker for {title_hash} in bag '{bag_id}'")

    def get_tiddler_versions(
        self, bag_id: str, title_hash: str, limit: int = 50
    ) -> list[dict]:
        """Get version history for a tiddler in a bag."""
        s3_key = self._get_tiddler_key(bag_id, title_hash)
        versions = []

        try:
            paginator = self._client.get_paginator("list_object_versions")
            page_iterator = paginator.paginate(
                Bucket=self.bucket, Prefix=s3_key, PaginationConfig={"MaxItems": limit}
            )

            for page in page_iterator:
                for version in page.get("Versions", []):
                    if version["Key"] != s3_key:
                        continue
                    versions.append({
                        "version_id": version["VersionId"],
                        "etag": version["ETag"].strip('"'),
                        "last_modified": version["LastModified"].isoformat(),
                        "size": version["Size"],
                        "is_delete_marker": False,
                        "is_latest": version.get("IsLatest", False),
                    })

                for marker in page.get("DeleteMarkers", []):
                    if marker["Key"] != s3_key:
                        continue
                    versions.append({
                        "version_id": marker["VersionId"],
                        "etag": "",
                        "last_modified": marker["LastModified"].isoformat(),
                        "size": 0,
                        "is_delete_marker": True,
                        "is_latest": marker.get("IsLatest", False),
                    })

            versions.sort(key=lambda v: v["last_modified"], reverse=True)
            return versions[:limit]

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code == "NoSuchKey":
                return []
            self._handle_client_error(e, f"list versions for {title_hash} in bag '{bag_id}'")

    def download_tiddler_version(
        self, bag_id: str, title_hash: str, version_id: str
    ) -> Optional[dict]:
        """Download a specific version of a tiddler from a bag."""
        s3_key = self._get_tiddler_key(bag_id, title_hash)

        try:
            response = self._client.get_object(
                Bucket=self.bucket, Key=s3_key, VersionId=version_id
            )

            if response.get("DeleteMarker"):
                return None

            tiddler_json = response["Body"].read().decode("utf-8")
            tiddler_data = json.loads(tiddler_json)

            is_latest = False
            try:
                head_response = self._client.head_object(Bucket=self.bucket, Key=s3_key)
                is_latest = head_response.get("VersionId") == version_id
            except ClientError:
                pass

            return {
                "tiddler_data": tiddler_data,
                "tiddler_json": tiddler_json,
                "etag": response.get("ETag", "").strip('"'),
                "version_id": version_id,
                "last_modified": response["LastModified"].isoformat(),
                "is_latest": is_latest,
            }

        except EndpointConnectionError:
            self._handle_connection_error()
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code in ["NoSuchVersion", "NoSuchKey"]:
                return None
            self._handle_client_error(
                e, f"download version {version_id} of {title_hash} in bag '{bag_id}'"
            )

    def compare_tiddler_versions(
        self, bag_id: str, title_hash: str, version_id_old: str, version_id_new: str
    ) -> Optional[dict]:
        """Compare two versions of a tiddler."""
        old_version = self.download_tiddler_version(bag_id, title_hash, version_id_old)
        new_version = self.download_tiddler_version(bag_id, title_hash, version_id_new)

        if not old_version or not new_version:
            return None

        old_data = old_version["tiddler_data"]
        new_data = new_version["tiddler_data"]

        text_changed = old_data.get("text", "") != new_data.get("text", "")

        old_tags = set(
            old_data.get("tags", []) if isinstance(old_data.get("tags"), list) else []
        )
        new_tags = set(
            new_data.get("tags", []) if isinstance(new_data.get("tags"), list) else []
        )
        tags_changed = old_tags != new_tags

        fields_changed = []
        all_fields = set(old_data.keys()) | set(new_data.keys())
        for field in all_fields:
            if field in ["text", "tags"]:
                continue
            if old_data.get(field) != new_data.get(field):
                fields_changed.append(field)

        return {
            "old": {
                "tiddler_data": old_data,
                "version_id": version_id_old,
                "modified": old_data.get("modified", ""),
                "last_modified": old_version["last_modified"],
            },
            "new": {
                "tiddler_data": new_data,
                "version_id": version_id_new,
                "modified": new_data.get("modified", ""),
                "last_modified": new_version["last_modified"],
            },
            "text_changed": text_changed,
            "tags_changed": tags_changed,
            "fields_changed": fields_changed,
        }

    def diff_tiddler_versions(
        self, bag_id: str, title_hash: str,
        version_id_old: str, version_id_new: str,
        diff_format: str = 'unified'
    ) -> Optional[dict]:
        """Generate a text diff between two versions of a tiddler."""
        import difflib

        old_version = self.download_tiddler_version(bag_id, title_hash, version_id_old)
        new_version = self.download_tiddler_version(bag_id, title_hash, version_id_new)

        if not old_version or not new_version:
            return None

        old_text = old_version["tiddler_data"].get("text", "")
        new_text = new_version["tiddler_data"].get("text", "")

        old_lines = old_text.splitlines(keepends=True)
        new_lines = new_text.splitlines(keepends=True)

        text_changed = old_text != new_text

        if diff_format == 'html':
            differ = difflib.HtmlDiff(wrapcolumn=80)
            diff_output = differ.make_table(
                old_lines, new_lines,
                fromdesc='Previous Version', todesc='Current Version',
                context=True, numlines=3
            )
        elif diff_format == 'inline':
            diff_output = self._build_inline_diff(old_lines, new_lines)
        else:
            diff_lines = list(difflib.unified_diff(
                old_lines, new_lines,
                fromfile='Previous Version', tofile='Current Version',
                n=3
            ))
            diff_output = ''.join(diff_lines)

        return {
            "diff": diff_output,
            "format": diff_format,
            "text_changed": text_changed,
            "old_modified": old_version.get("last_modified", ""),
            "new_modified": new_version.get("last_modified", ""),
        }

    def _build_inline_diff(self, old_lines: list, new_lines: list) -> list:
        """Build an inline diff with character-level highlighting."""
        import difflib
        from html import escape

        diff_lines = list(difflib.unified_diff(old_lines, new_lines, n=3))
        result = []
        i = 0

        while i < len(diff_lines):
            line = diff_lines[i]

            if line.startswith('--- ') or line.startswith('+++ '):
                i += 1
                continue

            if line.startswith('@@'):
                result.append({'type': 'header', 'html': escape(line.rstrip('\n'))})
                i += 1
                continue

            if line.startswith('-'):
                del_lines = []
                while i < len(diff_lines) and diff_lines[i].startswith('-'):
                    del_lines.append(diff_lines[i][1:].rstrip('\n'))
                    i += 1

                add_lines = []
                while i < len(diff_lines) and diff_lines[i].startswith('+'):
                    add_lines.append(diff_lines[i][1:].rstrip('\n'))
                    i += 1

                max_pairs = max(len(del_lines), len(add_lines))
                for j in range(max_pairs):
                    if j < len(del_lines) and j < len(add_lines):
                        del_html = self._char_highlight(del_lines[j], add_lines[j], 'del')
                        add_html = self._char_highlight(del_lines[j], add_lines[j], 'add')
                        result.append({'type': 'delete', 'html': del_html})
                        result.append({'type': 'add', 'html': add_html})
                    elif j < len(del_lines):
                        result.append({
                            'type': 'delete',
                            'html': '<span class="diff-char-del">' + escape(del_lines[j]) + '</span>'
                        })
                    else:
                        result.append({
                            'type': 'add',
                            'html': '<span class="diff-char-add">' + escape(add_lines[j]) + '</span>'
                        })
                continue

            if line.startswith('+'):
                add_text = line[1:].rstrip('\n')
                result.append({
                    'type': 'add',
                    'html': '<span class="diff-char-add">' + escape(add_text) + '</span>'
                })
                i += 1
                continue

            ctx_text = line[1:].rstrip('\n') if line.startswith(' ') else line.rstrip('\n')
            result.append({'type': 'context', 'html': escape(ctx_text)})
            i += 1

        return result

    def _char_highlight(self, old_text: str, new_text: str, mode: str) -> str:
        """Generate HTML with character-level highlighting for a single line pair."""
        import difflib
        from html import escape

        sm = difflib.SequenceMatcher(None, old_text, new_text)
        parts = []

        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op == 'equal':
                if mode == 'del':
                    parts.append(escape(old_text[i1:i2]))
                else:
                    parts.append(escape(new_text[j1:j2]))
            elif op == 'delete':
                if mode == 'del':
                    parts.append('<span class="diff-char-del">' + escape(old_text[i1:i2]) + '</span>')
            elif op == 'insert':
                if mode == 'add':
                    parts.append('<span class="diff-char-add">' + escape(new_text[j1:j2]) + '</span>')
            elif op == 'replace':
                if mode == 'del':
                    parts.append('<span class="diff-char-del">' + escape(old_text[i1:i2]) + '</span>')
                else:
                    parts.append('<span class="diff-char-add">' + escape(new_text[j1:j2]) + '</span>')

        return ''.join(parts)
