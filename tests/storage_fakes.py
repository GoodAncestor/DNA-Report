"""Small stateful storage test double, no network."""
import io
from botocore.exceptions import ClientError


def missing(code="404"):
    return ClientError({"Error": {"Code": code}}, "test")


class Storage:
    def __init__(self):
        self.uploads = {}
        self.objects = {}
        self.calls = []
        self.keys = []
        self.completions = 0
        self.aborts = 0

    def create_multipart_upload(self, Bucket, Key):
        upload_id = str(len(self.keys) + 1)
        self.uploads[(Key, upload_id)] = {}
        self.keys.append((Key, upload_id))
        return {"UploadId": upload_id}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.calls.append((op, Params, ExpiresIn))
        return "https://storage.invalid/part/" + str(Params["PartNumber"])

    def put_part(self, n, content, upload=-1):
        self.uploads[self.keys[upload]][n] = content

    def upload_file(self, path, bucket, key):
        with open(path, "rb") as f:
            self.objects[key] = f.read()

    def list_parts(self, Bucket, Key, UploadId):
        try:
            parts = self.uploads[(Key, UploadId)]
        except KeyError:
            raise missing("NoSuchUpload")
        return {"Parts": [{"PartNumber": n, "Size": len(data), "ETag": '"test-' + str(n) + '"'}
                          for n, data in sorted(parts.items())]}

    def complete_multipart_upload(self, Bucket, Key, UploadId, MultipartUpload):
        parts = self.uploads.pop((Key, UploadId))
        self.objects[Key] = b"".join(parts[p["PartNumber"]] for p in MultipartUpload["Parts"])
        self.completions += 1

    def abort_multipart_upload(self, Bucket, Key, UploadId):
        if self.uploads.pop((Key, UploadId), None) is None:
            raise missing("NoSuchUpload")
        self.aborts += 1

    def head_object(self, Bucket, Key):
        if Key not in self.objects:
            raise missing()
        return {"ContentLength": len(self.objects[Key])}

    def get_object(self, Bucket, Key):
        length = self.head_object(Bucket, Key)["ContentLength"]
        return {"ContentLength": length, "Body": io.BytesIO(self.objects[Key])}

    def delete_object(self, Bucket, Key):
        self.objects.pop(Key, None)
