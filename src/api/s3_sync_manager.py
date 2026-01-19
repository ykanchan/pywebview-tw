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

    def __init__(self, access_key: str, secret_key: str, bucket: str, region: str = 'us-east-1'):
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
            's3',
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name=region
        )

    @staticmethod
    def title_to_hash(title: str) -> str:
        """Convert tiddler title to SHA256 hash for S3 key.

        Args:
            title: Tiddler title

        Returns:
            SHA256 hash of the title
        """
        return hashlib.sha256(title.encode('utf-8')).hexdigest()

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
        error_code = error.response.get('Error', {}).get('Code', '')
        error_message = error.response.get('Error', {}).get('Message', str(error))

        if error_code in ['InvalidAccessKeyId', 'SignatureDoesNotMatch', 'AccessDenied']:
            raise AuthenticationError(f"Authentication failed during {operation}: {error_message}")
        elif error_code in ['NoSuchBucket']:
            raise ConfigurationError(f"Bucket '{self.bucket}' not found")
        elif error_code == 'NoSuchKey':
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
            raise NetworkError("Unable to connect to S3. Check your network connection.")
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
            modified = tiddler_data.get('modified', '')
        except json.JSONDecodeError:
            modified = ''

        try:
            response = self._client.put_object(
                Bucket=self.bucket,
                Key=s3_key,
                Body=tiddler_json.encode('utf-8'),
                ContentType='application/json',
                Metadata={
                    'title': title[:256],  # S3 metadata has size limits
                    'modified': modified,
                    'title-hash': title_hash
                }
            )

            # Return ETag (remove quotes if present)
            etag = response.get('ETag', '').strip('"')
            return etag

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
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
            response = self._client.get_object(
                Bucket=self.bucket,
                Key=s3_key
            )

            body = response['Body'].read().decode('utf-8')
            etag = response.get('ETag', '').strip('"')

            return {
                "tiddler_data": json.loads(body),
                "tiddler_json": body,
                "etag": etag
            }

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'NoSuchKey':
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
            self._client.delete_object(
                Bucket=self.bucket,
                Key=s3_key
            )
            return True

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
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
            paginator = self._client.get_paginator('list_objects_v2')
            pages = paginator.paginate(Bucket=self.bucket, Prefix=prefix)

            for page in pages:
                for obj in page.get('Contents', []):
                    key = obj['Key']
                    etag = obj['ETag'].strip('"')

                    # Extract title_hash from key
                    # Key format: wikis/{wiki_id}/tiddlers/{title_hash}.json
                    if key.endswith('.json'):
                        title_hash = key.split('/')[-1].replace('.json', '')
                        result[title_hash] = etag

            return result

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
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
            response = self._client.get_object(
                Bucket=self.bucket,
                Key='registry.json'
            )

            body = response['Body'].read().decode('utf-8')
            etag = response.get('ETag', '').strip('"')

            return {
                "registry": json.loads(body),
                "etag": etag
            }

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'NoSuchKey':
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
                Key='registry.json',
                Body=registry_json.encode('utf-8'),
                ContentType='application/json',
                Metadata={
                    'updated_at': datetime.utcnow().isoformat() + 'Z'
                }
            )

            return response.get('ETag', '').strip('"')

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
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
            response = self._client.head_object(
                Bucket=self.bucket,
                Key=s3_key
            )
            return response.get('ETag', '').strip('"')

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == '404':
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
                tiddler['title_hash'] = title_hash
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
                Bucket=self.bucket,
                Prefix=prefix,
                MaxKeys=1
            )
            return response.get('KeyCount', 0) > 0

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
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
            paginator = self._client.get_paginator('list_objects_v2')
            pages = paginator.paginate(Bucket=self.bucket, Prefix=prefix)

            for page in pages:
                objects_to_delete = [{'Key': obj['Key']} for obj in page.get('Contents', [])]

                if objects_to_delete:
                    self._client.delete_objects(
                        Bucket=self.bucket,
                        Delete={'Objects': objects_to_delete}
                    )
                    deleted_count += len(objects_to_delete)

            return {"success": True, "deleted_count": deleted_count}

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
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
                Body=html_content.encode('utf-8'),
                ContentType='text/html',
                Metadata={
                    'wiki_id': wiki_id,
                    'updated_at': datetime.utcnow().isoformat() + 'Z'
                }
            )

            etag = response.get('ETag', '').strip('"')
            print(f"[S3SyncManager] Uploaded wiki HTML for {wiki_id}, ETag: {etag}")
            return etag

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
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
            response = self._client.get_object(
                Bucket=self.bucket,
                Key=s3_key
            )

            html_content = response['Body'].read().decode('utf-8')
            etag = response.get('ETag', '').strip('"')

            print(f"[S3SyncManager] Downloaded wiki HTML for {wiki_id}, size: {len(html_content)} bytes")
            return {
                "html_content": html_content,
                "etag": etag
            }

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == 'NoSuchKey':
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
            self._client.head_object(
                Bucket=self.bucket,
                Key=s3_key
            )
            return True

        except EndpointConnectionError:
            raise NetworkError("Unable to connect to S3. Check your network connection.")
        except NoCredentialsError:
            raise AuthenticationError("No AWS credentials provided")
        except ClientError as e:
            if e.response.get('Error', {}).get('Code') == '404':
                return False
            self._handle_client_error(e, f"check wiki HTML existence {wiki_id}")
