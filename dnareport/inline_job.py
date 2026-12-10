"""Run the synchronous web compatibility path with a real deadline."""
import base64
import json
import sys
from pathlib import Path

from fastapi import HTTPException

from .uploads import UploadError


def main():
    from .web import _run_prepared
    task = json.load(sys.stdin)
    target = Path(task["scratch"]) / "inline-result.json"
    try:
        response = _run_prepared(task["local"], task["scratch"], **task["kwargs"])
        result = {"status": response.status_code, "type": response.media_type,
                  "data": base64.b64encode(response.body).decode("ascii")}
    except UploadError as exc:
        result = {"upload_error": exc.body()["error"], "status": exc.status}
    except HTTPException as exc:
        result = {"error": exc.detail, "status": exc.status_code}
    with target.open("x") as stream:
        json.dump(result, stream)


if __name__ == "__main__":
    main()
