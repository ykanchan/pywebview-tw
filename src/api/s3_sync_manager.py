"""
S3 Sync Manager for TiddlyWiki

Manages all S3 operations using boto3 including upload, download,
list operations with ETag tracking for efficient sync.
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
    """Manages all S3 operations using boto3."""

    def __init__(
        self, access_key: str, secret_key: str, bucket: str, region: str = "us-east-1"
    ):
        """Initialize with S3 credentials.

        Args:
            access_key: AWS Access Key ID
            secret_key: AWS Secret Access Key
            bucket: S3 bucket name
            region: AWS region (default: us-east-1)
        """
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
        """Convert tiddler title to SHA256 hash for S3 key.

        Args:
            title: Tiddler title

        Returns:
            SHA256 hash of the title
        """
        return hashlib.sha256(title.encode("utf-8")).hexdigest()

    def _get_tiddler_key(self, wiki_id: str, title_hash: str) -> str:
        """Get S3 key for a tiddler.

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title

        Returns:
            S3 object key
        """
        return f"wikis/{wiki_id}/tiddlers/{title_hash}.json"

    def _handle_client_error(self, error: ClientError, operation: str):
        """Convert boto3 ClientError to appropriate exception.

        Args:
            error: The boto3 ClientError
            operation: Description of the operation being performed

        Raises:
            AuthenticationError: For auth-related errors
            ConfigurationError: For config-related errors
            S3SyncError: For other errors
        """
        error_code = error.response.get("Error", {}).get("Code", "")
        error_message = error.response.get("Error", {}).get("Message", str(error))

        if error_code in [
            "InvalidAccessKeyId",
            "SignatureDoesNotMatch",
            "AccessDenied",
        ]:
            raise AuthenticationError(
                f"Authentication failed during {operation}: {error_message}"
            )
        elif error_code in ["NoSuchBucket"]:
            raise ConfigurationError(f"Bucket '{self.bucket}' not found")
        elif error_code == "NoSuchKey":
            return None  # Object doesn't exist, not an error
        else:
            raise S3SyncError(f"S3 error during {operation}: {error_message}")

    def test_connection(self) -> dict:
        """Test S3 connectivity and permissions.

        Returns:
            dict with success status and any error message
        """
        try:
            # Try to list objects (limited to 1) to test read permission
            self._client.list_objects_v2(Bucket=self.bucket, MaxKeys=1)

            # Try to check if we can write by doing a head_bucket
            self._client.head_bucket(Bucket=self.bucket)

            return {"success": True, "message": "Connection successful"}

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, "connection test")

    def upload_tiddler(self, wiki_id: str, title: str, tiddler_json: str) -> str:
        """Upload a tiddler to S3.

        Args:
            wiki_id: Wiki identifier
            title: Tiddler title
            tiddler_json: Tiddler data as JSON string

        Returns:
            ETag of the uploaded object

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        title_hash = self.title_to_hash(title)
        s3_key = self._get_tiddler_key(wiki_id, title_hash)

        # Parse tiddler to get modified timestamp for metadata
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
                    "title": title[:256],  # S3 metadata has size limits
                    "modified": modified,
                    "title-hash": title_hash,
                },
            )

            # Return ETag (remove quotes if present)
            etag = response.get("ETag", "").strip('"')
            return etag

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"upload tiddler '{title}'")

    def download_tiddler(self, wiki_id: str, title_hash: str) -> Optional[dict]:
        """Download a tiddler from S3.

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title

        Returns:
            dict with tiddler_data and etag, or None if not found

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_tiddler_key(wiki_id, title_hash)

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
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            self._handle_client_error(e, f"download tiddler {title_hash}")

    def delete_tiddler(self, wiki_id: str, title_hash: str) -> bool:
        """Delete a tiddler from S3.

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title

        Returns:
            True if deleted successfully

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_tiddler_key(wiki_id, title_hash)

        try:
            self._client.delete_object(Bucket=self.bucket, Key=s3_key)
            return True

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"delete tiddler {title_hash}")

    def list_objects_with_etags(self, wiki_id: str) -> dict:
        """List all tiddlers for a wiki with their ETags.

        Uses paginated list_objects_v2 to get all objects.

        Args:
            wiki_id: Wiki identifier

        Returns:
            dict mapping title_hash to etag: {title_hash: etag, ...}

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        prefix = f"wikis/{wiki_id}/tiddlers/"
        result = {}

        try:
            paginator = self._client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=self.bucket, Prefix=prefix)

            for page in pages:
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    etag = obj["ETag"].strip('"')

                    # Extract title_hash from key
                    # Key format: wikis/{wiki_id}/tiddlers/{title_hash}.json
                    if key.endswith(".json"):
                        title_hash = key.split("/")[-1].replace(".json", "")
                        result[title_hash] = etag

            return result

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, "list tiddlers")

    def get_registry(self) -> Optional[dict]:
        """Download registry.json from S3.

        Returns:
            dict with registry data, or None if not found

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        try:
            response = self._client.get_object(Bucket=self.bucket, Key="registry.json")

            body = response["Body"].read().decode("utf-8")
            etag = response.get("ETag", "").strip('"')

            return {"registry": json.loads(body), "etag": etag}

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            self._handle_client_error(e, "get registry")

    def put_registry(self, registry: dict) -> str:
        """Upload registry.json to S3.

        Args:
            registry: Registry data dict

        Returns:
            ETag of the uploaded object

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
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
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, "put registry")

    def get_object_etag(self, wiki_id: str, title_hash: str) -> Optional[str]:
        """Get ETag of a specific tiddler without downloading content.

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title

        Returns:
            ETag string, or None if object doesn't exist

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_tiddler_key(wiki_id, title_hash)

        try:
            response = self._client.head_object(Bucket=self.bucket, Key=s3_key)
            return response.get("ETag", "").strip('"')

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "404":
                return None
            self._handle_client_error(e, f"get etag for {title_hash}")

    def batch_download_tiddlers(self, wiki_id: str, title_hashes: list) -> list:
        """Download multiple tiddlers.

        Args:
            wiki_id: Wiki identifier
            title_hashes: List of SHA256 hashes of tiddler titles

        Returns:
            List of dicts with tiddler_data, etag, and title_hash

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        results = []

        for title_hash in title_hashes:
            tiddler = self.download_tiddler(wiki_id, title_hash)
            if tiddler:
                tiddler["title_hash"] = title_hash
                results.append(tiddler)

        return results

    def wiki_exists_in_s3(self, wiki_id: str) -> bool:
        """Check if a wiki has any tiddlers in S3.

        Args:
            wiki_id: Wiki identifier

        Returns:
            True if wiki has tiddlers in S3
        """
        prefix = f"wikis/{wiki_id}/tiddlers/"

        try:
            response = self._client.list_objects_v2(
                Bucket=self.bucket, Prefix=prefix, MaxKeys=1
            )
            return response.get("KeyCount", 0) > 0

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"check wiki existence {wiki_id}")

    def delete_wiki_from_s3(self, wiki_id: str) -> dict:
        """Delete all tiddlers for a wiki from S3.

        Args:
            wiki_id: Wiki identifier

        Returns:
            dict with deleted count

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        prefix = f"wikis/{wiki_id}/"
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
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"delete wiki {wiki_id}")

    # =========================================================================
    # Wiki HTML File Operations
    # =========================================================================

    def _get_wiki_html_key(self, wiki_id: str) -> str:
        """Get S3 key for a wiki HTML file.

        Args:
            wiki_id: Wiki identifier

        Returns:
            S3 object key for the HTML file
        """
        return f"wikis/{wiki_id}/wiki.html"

    def upload_wiki_html(self, wiki_id: str, html_content: str) -> str:
        """Upload wiki HTML file to S3.

        Args:
            wiki_id: Wiki identifier
            html_content: Full HTML content of the wiki

        Returns:
            ETag of the uploaded object

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_wiki_html_key(wiki_id)

        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=html_content.encode("utf-8"),
                ContentType="text/html",
                Metadata={
                    "wiki_id": wiki_id,
                    "updated_at": datetime.utcnow().isoformat() + "Z",
                },
            )

            etag = response.get("ETag", "").strip('"')
            print(f"[S3SyncManager] Uploaded wiki HTML for {wiki_id}, ETag: {etag}")
            return etag

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"upload wiki HTML for {wiki_id}")

    def download_wiki_html(self, wiki_id: str) -> Optional[dict]:
        """Download wiki HTML file from S3.

        Args:
            wiki_id: Wiki identifier

        Returns:
            dict with html_content and etag, or None if not found

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_wiki_html_key(wiki_id)

        try:
            response = self._client.get_object(Bucket=self.bucket, Key=s3_key)

            html_content = response["Body"].read().decode("utf-8")
            etag = response.get("ETag", "").strip('"')

            print(
                f"[S3SyncManager] Downloaded wiki HTML for {wiki_id}, size: {len(html_content)} bytes"
            )
            return {"html_content": html_content, "etag": etag}

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                print(f"[S3SyncManager] No wiki HTML found for {wiki_id}")
                return None
            self._handle_client_error(e, f"download wiki HTML for {wiki_id}")

    def wiki_html_exists(self, wiki_id: str) -> bool:
        """Check if a wiki HTML file exists in S3.

        Args:
            wiki_id: Wiki identifier

        Returns:
            True if HTML file exists in S3
        """
        s3_key = self._get_wiki_html_key(wiki_id)

        try:
            self._client.head_object(Bucket=self.bucket, Key=s3_key)
            return True

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "404":
                return False
            self._handle_client_error(e, f"check wiki HTML existence {wiki_id}")

    # =========================================================================
    # Bag-Level Operations (Phase 6)
    # =========================================================================

    def _get_bag_tiddler_key(self, bag_id: str, title_hash: str) -> str:
        """Get S3 key for a tiddler in a bag.

        Args:
            bag_id: Bag identifier
            title_hash: SHA256 hash of tiddler title

        Returns:
            S3 object key for the tiddler
        """
        return f"bags/{bag_id}/tiddlers/{title_hash}.json"

    def upload_bag_tiddler(self, bag_id: str, title: str, tiddler_json: str) -> str:
        """Upload a tiddler to a bag in S3.

        Args:
            bag_id: Bag identifier
            title: Tiddler title
            tiddler_json: Tiddler data as JSON string

        Returns:
            ETag of the uploaded object

        Raises:
            AuthenticationError: If AWS credentials are invalid
            NetworkError: If cannot connect to S3
            S3SyncError: For other S3 errors
        """
        title_hash = self.title_to_hash(title)
        s3_key = self._get_bag_tiddler_key(bag_id, title_hash)

        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=tiddler_json.encode("utf-8"),
                ContentType="application/json",
                Metadata={
                    "title": title,
                    "uploaded_at": datetime.utcnow().isoformat() + "Z",
                },
            )
            etag = response.get("ETag", "").strip('"')
            print(f"[S3] Uploaded bag tiddler: {bag_id}/{title} (ETag: {etag})")
            return etag

        except EndpointConnectionError:
            raise NetworkError(
                "Cannot connect to S3. Check your internet connection and endpoint."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"upload bag tiddler '{title}' to bag {bag_id}")

    def download_bag_tiddler(self, bag_id: str, title_hash: str) -> Optional[dict]:
        """Download a tiddler from a bag in S3.

        Args:
            bag_id: Bag identifier
            title_hash: SHA256 hash of tiddler title

        Returns:
            dict with tiddler_data and etag, or None if not found

        Raises:
            AuthenticationError: If AWS credentials are invalid
            NetworkError: If cannot connect to S3
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_bag_tiddler_key(bag_id, title_hash)

        try:
            response = self._client.get_object(Bucket=self.bucket, Key=s3_key)
            tiddler_data = response["Body"].read().decode("utf-8")
            etag = response.get("ETag", "").strip('"')

            return {"tiddler_data": tiddler_data, "etag": etag}

        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                return None
            self._handle_client_error(e, f"download bag tiddler {title_hash} from bag {bag_id}")
        except EndpointConnectionError:
            raise NetworkError(
                "Cannot connect to S3. Check your internet connection and endpoint."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")

    def list_bag_tiddlers(self, bag_id: str) -> list:
        """List all tiddlers in a bag on S3.

        Args:
            bag_id: Bag identifier

        Returns:
            List of dicts with keys: title_hash, etag, size, last_modified

        Raises:
            AuthenticationError: If AWS credentials are invalid
            NetworkError: If cannot connect to S3
            S3SyncError: For other S3 errors
        """
        prefix = f"bags/{bag_id}/tiddlers/"
        tiddlers = []

        try:
            paginator = self._client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=self.bucket, Prefix=prefix)

            for page in pages:
                if "Contents" not in page:
                    break

                for obj in page["Contents"]:
                    # Extract title_hash from key: bags/{bag_id}/tiddlers/{hash}.json
                    key = obj["Key"]
                    if not key.endswith(".json"):
                        continue

                    title_hash = key.split("/")[-1].replace(".json", "")

                    tiddlers.append(
                        {
                            "title_hash": title_hash,
                            "etag": obj.get("ETag", "").strip('"'),
                            "size": obj.get("Size", 0),
                            "last_modified": obj.get("LastModified"),
                        }
                    )

            return tiddlers

        except EndpointConnectionError:
            raise NetworkError(
                "Cannot connect to S3. Check your internet connection and endpoint."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"list tiddlers for bag {bag_id}")

    def delete_bag_tiddler(self, bag_id: str, title_hash: str) -> bool:
        """Delete a tiddler from a bag in S3.

        Args:
            bag_id: Bag identifier
            title_hash: SHA256 hash of tiddler title

        Returns:
            True if deleted successfully

        Raises:
            AuthenticationError: If AWS credentials are invalid
            NetworkError: If cannot connect to S3
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_bag_tiddler_key(bag_id, title_hash)

        try:
            self._client.delete_object(Bucket=self.bucket, Key=s3_key)
            print(f"[S3] Deleted bag tiddler: {bag_id}/{title_hash}")
            return True

        except EndpointConnectionError:
            raise NetworkError(
                "Cannot connect to S3. Check your internet connection and endpoint."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"delete bag tiddler {title_hash} from bag {bag_id}")

    def delete_bag(self, bag_id: str) -> bool:
        """Delete all tiddlers in a bag from S3.

        Args:
            bag_id: Bag identifier

        Returns:
            True if deleted successfully
        """
        prefix = f"bags/{bag_id}/tiddlers/"

        try:
            # List all objects under the bag prefix
            paginator = self._client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=self.bucket, Prefix=prefix)

            objects_to_delete = []
            for page in pages:
                for obj in page.get("Contents", []):
                    objects_to_delete.append({"Key": obj["Key"]})

            if objects_to_delete:
                # Delete in batches of 1000 (S3 limit)
                for i in range(0, len(objects_to_delete), 1000):
                    batch = objects_to_delete[i : i + 1000]
                    self._client.delete_objects(
                        Bucket=self.bucket, Delete={"Objects": batch}
                    )

                print(f"[S3] Deleted bag {bag_id} ({len(objects_to_delete)} objects)")
            else:
                print(f"[S3] Bag {bag_id} was empty or not found")

            return True

        except EndpointConnectionError:
            raise NetworkError(
                "Cannot connect to S3. Check your internet connection and endpoint."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"delete bag {bag_id}")

    # =========================================================================
    # Recipe Metadata Operations
    # =========================================================================

    def _get_recipe_metadata_key(self, wiki_id: str) -> str:
        """Get S3 key for a wiki's recipe metadata file.

        Args:
            wiki_id: Wiki identifier

        Returns:
            S3 object key for the recipe.json file
        """
        return f"wikis/{wiki_id}/recipe.json"

    def upload_recipe_metadata(self, wiki_id: str, recipe_data: dict) -> str:
        """Upload recipe metadata (plugins, bags) to S3.

        Args:
            wiki_id: Wiki identifier
            recipe_data: Dictionary containing:
                - plugins: List of plugin titles
                - bags: List of bag metadata dicts
                - plugin_hash: SHA256 hash of plugin configuration
                - updated_at: ISO timestamp

        Returns:
            ETag of the uploaded object

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_recipe_metadata_key(wiki_id)

        try:
            import json

            json_content = json.dumps(recipe_data, indent=2, ensure_ascii=False)

            response = self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=json_content.encode("utf-8"),
                ContentType="application/json",
                Metadata={
                    "wiki_id": wiki_id,
                    "updated_at": recipe_data.get("updated_at", datetime.utcnow().isoformat() + "Z"),
                },
            )

            etag = response.get("ETag", "").strip('"')
            print(f"[S3SyncManager] Uploaded recipe metadata for {wiki_id}, ETag: {etag}")
            return etag

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            self._handle_client_error(e, f"upload recipe metadata for {wiki_id}")

    def download_recipe_metadata(self, wiki_id: str) -> Optional[dict]:
        """Download recipe metadata (plugins, bags) from S3.

        Args:
            wiki_id: Wiki identifier

        Returns:
            dict with recipe_data and etag:
                {
                    'recipe_data': {
                        'plugins': [...],
                        'bags': [...],
                        'plugin_hash': str,
                        'updated_at': str
                    },
                    'etag': str
                }
            or None if not found

        Raises:
            NetworkError: If network is unavailable
            AuthenticationError: If credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_recipe_metadata_key(wiki_id)

        try:
            import json

            response = self._client.get_object(Bucket=self.bucket, Key=s3_key)

            json_content = response["Body"].read().decode("utf-8")
            recipe_data = json.loads(json_content)
            etag = response.get("ETag", "").strip('"')

            print(
                f"[S3SyncManager] Downloaded recipe metadata for {wiki_id}, plugins: {len(recipe_data.get('plugins', []))}"
            )
            return {"recipe_data": recipe_data, "etag": etag}

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "NoSuchKey":
                print(f"[S3SyncManager] No recipe metadata found for {wiki_id}")
                return None
            self._handle_client_error(e, f"download recipe metadata for {wiki_id}")

    # =========================================================================
    # Version History Methods
    # =========================================================================

    def has_delete_marker(self, wiki_id: str, title_hash: str) -> bool:
        """Check if the latest version of a tiddler is a delete marker.

        This is used to detect Scenario 4: local save when remote was deleted.
        A delete marker indicates the tiddler was explicitly deleted on S3
        (as opposed to never existing, which would return 404).

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title

        Returns:
            True if the latest version is a delete marker, False otherwise
            (including if the object never existed)

        Raises:
            NetworkError: If connection to S3 fails
            AuthenticationError: If AWS credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_tiddler_key(wiki_id, title_hash)

        try:
            # List versions with limit 1 to get just the latest
            response = self._client.list_object_versions(
                Bucket=self.bucket,
                Prefix=s3_key,
                MaxKeys=1
            )

            # Check if there's a delete marker that matches our exact key
            for marker in response.get("DeleteMarkers", []):
                if marker["Key"] == s3_key and marker.get("IsLatest", False):
                    print(f"[S3SyncManager] Found delete marker for {title_hash}")
                    return True

            # Also check Versions - if there's a latest version, no delete marker
            for version in response.get("Versions", []):
                if version["Key"] == s3_key and version.get("IsLatest", False):
                    return False

            # No versions at all - object never existed
            return False

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code == "NoSuchKey":
                return False
            self._handle_client_error(e, f"check delete marker for {title_hash}")

    def get_tiddler_versions(
        self, wiki_id: str, title_hash: str, limit: int = 50
    ) -> list[dict]:
        """Get version history for a specific tiddler from S3.

        Returns metadata for all versions without downloading content.

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title
            limit: Maximum number of versions to return (default: 50)

        Returns:
            list of version metadata dicts:
            [{
                'version_id': str,
                'etag': str,
                'last_modified': str,  # ISO format
                'size': int,
                'is_delete_marker': bool,
                'is_latest': bool,
                'modified': str  # TiddlyWiki timestamp from metadata if available
            }]

        Raises:
            NetworkError: If connection to S3 fails
            AuthenticationError: If AWS credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_tiddler_key(wiki_id, title_hash)
        versions = []

        try:
            # Use paginator to handle large version lists
            paginator = self._client.get_paginator("list_object_versions")
            page_iterator = paginator.paginate(
                Bucket=self.bucket, Prefix=s3_key, PaginationConfig={"MaxItems": limit}
            )

            for page in page_iterator:
                # Process regular versions
                for version in page.get("Versions", []):
                    # Filter to exact key match (Prefix can match substrings)
                    if version["Key"] != s3_key:
                        continue

                    version_data = {
                        "version_id": version["VersionId"],
                        "etag": version["ETag"].strip('"'),
                        "last_modified": version["LastModified"].isoformat(),
                        "size": version["Size"],
                        "is_delete_marker": False,
                        "is_latest": version.get("IsLatest", False),
                    }

                    # Try to get TiddlyWiki modified timestamp from metadata
                    # Note: metadata is not available in list_object_versions
                    # Would need separate HEAD request per version, which is expensive
                    # So we'll leave it as optional enhancement

                    versions.append(version_data)

                # Process delete markers
                for marker in page.get("DeleteMarkers", []):
                    # Filter to exact key match
                    if marker["Key"] != s3_key:
                        continue

                    versions.append(
                        {
                            "version_id": marker["VersionId"],
                            "etag": "",
                            "last_modified": marker["LastModified"].isoformat(),
                            "size": 0,
                            "is_delete_marker": True,
                            "is_latest": marker.get("IsLatest", False),
                        }
                    )

            # Sort by last_modified descending (newest first)
            versions.sort(key=lambda v: v["last_modified"], reverse=True)

            # Limit results
            return versions[:limit]

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code == "NoSuchKey":
                # No versions exist for this tiddler
                return []
            self._handle_client_error(e, f"list versions for {title_hash}")

    def download_tiddler_version(
        self, wiki_id: str, title_hash: str, version_id: str
    ) -> Optional[dict]:
        """Download a specific version of a tiddler from S3.

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title
            version_id: S3 VersionId to retrieve

        Returns:
            dict with tiddler data:
            {
                'tiddler_data': dict,      # Parsed tiddler JSON
                'tiddler_json': str,       # Raw tiddler JSON string
                'etag': str,
                'version_id': str,
                'last_modified': str,       # ISO format
                'is_latest': bool
            }
            Returns None if version doesn't exist or is a delete marker

        Raises:
            NetworkError: If connection to S3 fails
            AuthenticationError: If AWS credentials are invalid
            S3SyncError: For other S3 errors
        """
        s3_key = self._get_tiddler_key(wiki_id, title_hash)

        try:
            # Download specific version
            response = self._client.get_object(
                Bucket=self.bucket, Key=s3_key, VersionId=version_id
            )

            # Check if this is a delete marker (shouldn't happen with get_object)
            if response.get("DeleteMarker"):
                print(f"[S3SyncManager] Version {version_id} is a delete marker")
                return None

            # Read and parse tiddler JSON
            tiddler_json = response["Body"].read().decode("utf-8")
            tiddler_data = json.loads(tiddler_json)

            # Check if this is the latest version
            # We can determine this by comparing VersionId with latest
            is_latest = False
            try:
                head_response = self._client.head_object(Bucket=self.bucket, Key=s3_key)
                is_latest = head_response.get("VersionId") == version_id
            except ClientError:
                pass  # If HEAD fails, we just don't know if it's latest

            return {
                "tiddler_data": tiddler_data,
                "tiddler_json": tiddler_json,
                "etag": response.get("ETag", "").strip('"'),
                "version_id": version_id,
                "last_modified": response["LastModified"].isoformat(),
                "is_latest": is_latest,
            }

        except EndpointConnectionError:
            raise NetworkError(
                "Unable to connect to S3. Check your network connection."
            )
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code")
            if error_code == "NoSuchVersion":
                print(f"[S3SyncManager] Version not found: {version_id}")
                return None
            if error_code == "NoSuchKey":
                print(f"[S3SyncManager] Tiddler not found: {title_hash}")
                return None
            self._handle_client_error(
                e, f"download version {version_id} of {title_hash}: {str(e)}"
            )

    def compare_tiddler_versions(
        self, wiki_id: str, title_hash: str, version_id_old: str, version_id_new: str
    ) -> Optional[dict]:
        """Compare two versions of a tiddler.

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title
            version_id_old: VersionId of older version
            version_id_new: VersionId of newer version

        Returns:
            dict with comparison results:
            {
                'old': {
                    'tiddler_data': dict,
                    'version_id': str,
                    'modified': str,  # TiddlyWiki timestamp if available
                    'last_modified': str  # S3 timestamp
                },
                'new': {
                    'tiddler_data': dict,
                    'version_id': str,
                    'modified': str,
                    'last_modified': str
                },
                'text_changed': bool,
                'tags_changed': bool,
                'fields_changed': list[str]  # List of field names that changed
            }
            Returns None if either version doesn't exist

        Raises:
            NetworkError: If connection to S3 fails
            AuthenticationError: If AWS credentials are invalid
            S3SyncError: For other S3 errors
        """
        # Download both versions
        old_version = self.download_tiddler_version(wiki_id, title_hash, version_id_old)
        new_version = self.download_tiddler_version(wiki_id, title_hash, version_id_new)

        if not old_version or not new_version:
            print(f"[S3SyncManager] Cannot compare - one or both versions not found")
            return None

        old_data = old_version["tiddler_data"]
        new_data = new_version["tiddler_data"]

        # Compare text field
        text_changed = old_data.get("text", "") != new_data.get("text", "")

        # Compare tags
        old_tags = set(
            old_data.get("tags", []) if isinstance(old_data.get("tags"), list) else []
        )
        new_tags = set(
            new_data.get("tags", []) if isinstance(new_data.get("tags"), list) else []
        )
        tags_changed = old_tags != new_tags

        # Find all fields that changed
        fields_changed = []
        all_fields = set(old_data.keys()) | set(new_data.keys())

        for field in all_fields:
            # Skip fields we've already compared
            if field in ["text", "tags"]:
                continue

            old_value = old_data.get(field)
            new_value = new_data.get(field)

            if old_value != new_value:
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
        self, wiki_id: str, title_hash: str,
        version_id_old: str, version_id_new: str,
        diff_format: str = 'unified'
    ) -> Optional[dict]:
        """Generate a text diff between two versions of a tiddler.

        Args:
            wiki_id: Wiki identifier
            title_hash: SHA256 hash of tiddler title
            version_id_old: VersionId of older version
            version_id_new: VersionId of newer version
            diff_format: 'unified' for unified diff lines, 'html' for side-by-side HTML table

        Returns:
            dict with diff results, or None if versions not found
        """
        import difflib

        old_version = self.download_tiddler_version(wiki_id, title_hash, version_id_old)
        new_version = self.download_tiddler_version(wiki_id, title_hash, version_id_new)

        if not old_version or not new_version:
            print(f"[S3SyncManager] Cannot diff - one or both versions not found")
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
        """Build an inline diff with character-level highlighting.

        Returns a list of line dicts: [{type: 'context'|'add'|'delete'|'header', html: str}, ...]
        The html field contains pre-escaped text with <span> tags for character-level changes.
        """
        import difflib
        from html import escape

        # Get unified diff for line-level structure
        diff_lines = list(difflib.unified_diff(old_lines, new_lines, n=3))

        result = []
        i = 0
        while i < len(diff_lines):
            line = diff_lines[i]

            # Skip --- and +++ file headers
            if line.startswith('--- ') or line.startswith('+++ '):
                i += 1
                continue

            # Hunk header
            if line.startswith('@@'):
                result.append({'type': 'header', 'html': escape(line.rstrip('\n'))})
                i += 1
                continue

            # Collect consecutive deletion lines
            if line.startswith('-'):
                del_lines = []
                while i < len(diff_lines) and diff_lines[i].startswith('-'):
                    del_lines.append(diff_lines[i][1:].rstrip('\n'))
                    i += 1

                # Collect consecutive addition lines that follow
                add_lines = []
                while i < len(diff_lines) and diff_lines[i].startswith('+'):
                    add_lines.append(diff_lines[i][1:].rstrip('\n'))
                    i += 1

                # Pair up del/add lines for character-level diff
                max_pairs = max(len(del_lines), len(add_lines))
                for j in range(max_pairs):
                    if j < len(del_lines) and j < len(add_lines):
                        # Both exist — do character-level diff
                        del_html = self._char_highlight(del_lines[j], add_lines[j], 'del')
                        add_html = self._char_highlight(del_lines[j], add_lines[j], 'add')
                        result.append({'type': 'delete', 'html': del_html})
                        result.append({'type': 'add', 'html': add_html})
                    elif j < len(del_lines):
                        # Only deletion (no paired addition)
                        result.append({'type': 'delete', 'html': '<span class="diff-char-del">' + escape(del_lines[j]) + '</span>'})
                    else:
                        # Only addition (no paired deletion)
                        result.append({'type': 'add', 'html': '<span class="diff-char-add">' + escape(add_lines[j]) + '</span>'})
                continue

            # Addition lines without preceding deletions
            if line.startswith('+'):
                add_text = line[1:].rstrip('\n')
                result.append({'type': 'add', 'html': '<span class="diff-char-add">' + escape(add_text) + '</span>'})
                i += 1
                continue

            # Context line (starts with ' ')
            ctx_text = line[1:].rstrip('\n') if line.startswith(' ') else line.rstrip('\n')
            result.append({'type': 'context', 'html': escape(ctx_text)})
            i += 1

        return result

    def _char_highlight(self, old_text: str, new_text: str, mode: str) -> str:
        """Generate HTML with character-level highlighting for a single line pair.

        Args:
            old_text: The old (deleted) line text
            new_text: The new (added) line text
            mode: 'del' to highlight what was removed, 'add' to highlight what was added

        Returns:
            HTML string with <span> tags marking changed characters
        """
        import difflib
        from html import escape

        sm = difflib.SequenceMatcher(None, old_text, new_text)
        parts = []

        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op == 'equal':
                # Same text in both — show as-is
                if mode == 'del':
                    parts.append(escape(old_text[i1:i2]))
                else:
                    parts.append(escape(new_text[j1:j2]))
            elif op == 'delete':
                if mode == 'del':
                    parts.append('<span class="diff-char-del">' + escape(old_text[i1:i2]) + '</span>')
                # In 'add' mode, deleted chars don't appear
            elif op == 'insert':
                if mode == 'add':
                    parts.append('<span class="diff-char-add">' + escape(new_text[j1:j2]) + '</span>')
                # In 'del' mode, inserted chars don't appear
            elif op == 'replace':
                if mode == 'del':
                    parts.append('<span class="diff-char-del">' + escape(old_text[i1:i2]) + '</span>')
                else:
                    parts.append('<span class="diff-char-add">' + escape(new_text[j1:j2]) + '</span>')

        return ''.join(parts)
