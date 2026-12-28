"""Checks every S3 request the archive uploader sends against the real botocore service model.

Not part of the installed suite (unittest discovery only collects test*.py), because the release
environment has no AWS SDK and a skipped case would fail its zero-skip gate. Hosted checks run it with the
hash-pinned SDK in scripts/aws/sdk-requirements.txt.
"""

import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_archive_multipart import HEADER, b64, composite  # first: its helper import puts scripts/ on the path

import aws_archive  # noqa: E402
import factory_recovery as recovery  # noqa: E402


class Requests(unittest.TestCase):
    """The real S3 model accepts every request shape the uploader sends."""

    def test_multipart_request_shapes(self):
        import botocore.session
        from botocore.stub import Stubber
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.multiple(aws_archive, PART=16, SINGLE=32, PARTS=10))
        data = HEADER + b"x" * 18
        path = work / ("mw-" + "c" * 32 + ".age")
        path.write_bytes(data)
        path.chmod(0o600)
        export = dict(output=str(path), recipient="r", bytes=40, sha256=hashlib.sha256(data).hexdigest(), updated=1)
        cfg = dict(controller="a" * 32, recipient="r", bucket="archive", key=recovery.KEY, account="0" * 12)

        class Reads:
            """Matches a body that reads, from its start, exactly these bytes."""
            def __init__(self, data):
                self.data = data

            def __eq__(self, body):
                body.seek(0)
                return body.read() == self.data

        client = botocore.session.get_session().create_client(
            "s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        target = dict(Bucket="archive", Key=recovery.KEY, ExpectedBucketOwner="0" * 12)
        chunks = [data[i:i + 16] for i in range(0, 40, 16)]
        sums = [b64(hashlib.sha256(c).digest()) for c in chunks]
        with Stubber(client) as stub:
            stub.add_response("create_multipart_upload", dict(UploadId="u"), dict(
                target, ChecksumAlgorithm="SHA256", ServerSideEncryption="AES256",
                Metadata=dict(controller="a" * 32, recipient="r")))
            stub.add_response("upload_part", dict(ETag="e1", ChecksumSHA256=sums[0]), dict(
                target, UploadId="u", PartNumber=1, Body=Reads(chunks[0]), ChecksumSHA256=sums[0]))
            stub.add_client_error("upload_part", "SlowDown", http_status_code=503)
            for n in (2, 3):
                stub.add_response("upload_part", dict(ETag="e%d" % n, ChecksumSHA256=sums[n - 1]), dict(
                    target, UploadId="u", PartNumber=n, Body=Reads(chunks[n - 1]), ChecksumSHA256=sums[n - 1]))
            parts = [dict(PartNumber=n, ETag="e%d" % n, ChecksumSHA256=sums[n - 1]) for n in (1, 2, 3)]
            stub.add_response("complete_multipart_upload",
                              dict(VersionId="v", ChecksumSHA256=composite(data, 16)),
                              dict(target, UploadId="u", MultipartUpload=dict(Parts=parts)))
            receipt = aws_archive.send(client, cfg, export, work, os.getuid())
            stub.assert_no_pending_responses()
        self.assertEqual((receipt["version"], receipt["parts"]), ("v", 3))
        with Stubber(client) as stub:
            stub.add_response("create_multipart_upload", dict(UploadId="u"))
            stub.add_client_error("upload_part", "InternalError", http_status_code=500)
            stub.add_client_error("upload_part", "InternalError", http_status_code=500)
            stub.add_client_error("upload_part", "InternalError", http_status_code=500)
            stub.add_response("abort_multipart_upload", {}, dict(target, UploadId="u"))
            with self.assertRaises(Exception):
                aws_archive.send(client, cfg, export, work, os.getuid())
            stub.assert_no_pending_responses()


if __name__ == "__main__":
    unittest.main()
