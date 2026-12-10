"""Quota-backed, resumable R2 upload sessions. Redis never stores the upload token."""
import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from dataclasses import dataclass

from . import job_state

TTL = 24 * 3600
LEASES = "dnareport:upload-leases:v2"
GLOBAL_BYTES = int(os.getenv("DNAREPORT_UPLOAD_GLOBAL_BYTES", str(128 * 1024**3)))
CLIENT_BYTES = int(os.getenv("DNAREPORT_UPLOAD_CLIENT_BYTES", str(24 * 1024**3)))
GLOBAL_SESSIONS = int(os.getenv("DNAREPORT_UPLOAD_GLOBAL_SESSIONS", "128"))
CLIENT_SESSIONS = int(os.getenv("DNAREPORT_UPLOAD_CLIENT_SESSIONS", "4"))

_RESERVE = """
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
local leases = redis.call('ZRANGE', KEYS[1], 0, -1)
if #leases >= tonumber(ARGV[7]) then return 0 end
local total, owned, sessions = tonumber(ARGV[4]), tonumber(ARGV[4]), 1
for _, member in ipairs(leases) do
  local owner, size = string.match(member, '^([^:]+):(%d+):')
  total = total + tonumber(size)
  if owner == ARGV[3] then owned = owned + tonumber(size); sessions = sessions + 1 end
end
if total > tonumber(ARGV[5]) or owned > tonumber(ARGV[6]) or sessions > tonumber(ARGV[8]) then
  return 0
end
redis.call('ZADD', KEYS[1], ARGV[2], ARGV[9])
redis.call('SET', KEYS[2], ARGV[10], 'EX', ARGV[11])
return 1
"""


@dataclass
class Session:
    id: str
    token: str
    document: dict

    @property
    def store_key(self):
        return "dnareport:upload:v2:" + self.id

    @property
    def receipt(self):
        # A session can be retried even after the input was consumed. Domain
        # separation keeps upload and report credentials distinct.
        secret = hmac.digest(self.token.encode(), b"DNA-Report receipt v2", "sha256")
        return job_state.Receipt(self.document["job"], base64.urlsafe_b64encode(secret).decode().rstrip("="))

    @property
    def count(self):
        return (self.document["size"] + self.document["part_size"] - 1) // self.document["part_size"]

    def part_length(self, number):
        if type(number) is not int or not 1 <= number <= self.count:
            raise ValueError("Part is outside the declared file.")
        return min(self.document["part_size"],
                   self.document["size"] - (number - 1) * self.document["part_size"])

    def save(self, q):
        q.set(self.store_key, json.dumps(self.document), keepttl=True, xx=True)

    def release(self, q, *, forget=False):
        # Keep a finalized session for retries within its original TTL.
        with q.pipeline(transaction=True) as pipe:
            pipe.zrem(LEASES, self.document["lease"])
            if forget:
                pipe.delete(self.store_key)
            pipe.execute()


def reserve(q, *, owner, size, key, kind, part_size, flow):
    sid = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    owner = hashlib.sha256(owner.encode()).hexdigest()
    now = int(time.time())
    lease = f"{owner}:{size}:{sid}"
    doc = {"key": key, "kind": kind, "size": size, "part_size": part_size, "flow": flow,
           "lease": lease, "digest": job_state.digest(token), "job": uuid.uuid4().hex,
           "expires": now + TTL}
    session = Session(sid, token, doc)
    allowed = q.eval(_RESERVE, 2, LEASES, session.store_key, now, now + TTL, owner, size,
                     GLOBAL_BYTES, CLIENT_BYTES, GLOBAL_SESSIONS, CLIENT_SESSIONS,
                     lease, json.dumps(doc), TTL)
    return session if allowed else None


def load(q, sid, token):
    if (not isinstance(sid, str) or not job_state.JOB_ID.fullmatch(sid)
            or not isinstance(token, str) or not job_state.TOKEN.fullmatch(token)):
        return None
    raw = q.get("dnareport:upload:v2:" + sid)
    if not raw:
        return None
    doc = json.loads(raw)
    if not hmac.compare_digest(doc["digest"], job_state.digest(token)) or "upload_id" not in doc:
        return None
    return Session(sid, token, doc)
