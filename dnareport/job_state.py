"""Shared web/worker contract. Job IDs are internal identifiers, not secrets."""
import hashlib
import hmac
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass

PROTOCOL = 2
REPORT_TTL = 30 * 86400
STATE_TTL = 40 * 86400
PENDING_LIMIT = 24 * 3600
JOB_ID = re.compile(r"[0-9a-f]{32}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
QUEUE_MAX = int(os.getenv("DNAREPORT_QUEUE_MAX", "64"))


def queue_name(pool=""):
    return f"dnareport:jobs:v{PROTOCOL}" + (":" + pool if pool else "")


def state_key(job_id):
    return f"dnareport:job:{job_id}"


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Receipt:
    job_id: str
    token: str

    @classmethod
    def new(cls):
        return cls(uuid.uuid4().hex, secrets.token_urlsafe(32))

    def body(self):
        return {"job_id": self.job_id, "status": "queued",
                "claim_url": f"/claim/{self.job_id}#{self.token}", "report_token": self.token}


def state(q, job_id):
    return {k.decode(): v.decode() for k, v in q.hgetall(state_key(job_id)).items()}


def authorized(state_record, token):
    return (isinstance(token, str) and TOKEN.fullmatch(token)
            and hmac.compare_digest(state_record.get("token_digest", ""), digest(token)))


# Capacity check, durable state and enqueue are one Redis operation. A receipt
# can identify an upload finalization, making an interrupted response harmless.
_ENQUEUE = """
local existing = redis.call('HGET', KEYS[2], 'status')
if existing then
  if redis.call('HGET', KEYS[2], 'token_digest') == ARGV[1] then return 2 end
  return -1
end
if redis.call('LLEN', KEYS[1]) >= tonumber(ARGV[3]) then return 0 end
redis.call('HSET', KEYS[2], 'token_digest', ARGV[1], 'status', 'queued',
           'created', ARGV[2], 'expires', ARGV[6])
redis.call('EXPIRE', KEYS[2], ARGV[4])
redis.call('RPUSH', KEYS[1], ARGV[5])
return 1
"""


def enqueue(q, queue, receipt, payload):
    now = int(time.time())
    return int(q.eval(_ENQUEUE, 2, queue, state_key(receipt.job_id),
                      digest(receipt.token), now, QUEUE_MAX, STATE_TTL, payload,
                      now + REPORT_TTL))


# Never turn a revoked/expired job back into an accessible report. The
# worker only updates v2 jobs with an existing record.
_TRANSITION = """
local status = redis.call('HGET', KEYS[1], 'status')
if not status or status == 'revoked' or status == 'ready' or status == 'failed' then return 0 end
redis.call('HSET', KEYS[1], 'status', ARGV[1], 'reason', ARGV[2])
if ARGV[1] == 'ready' then redis.call('HSET', KEYS[1], 'expires', ARGV[3]) end
return 1
"""


def transition(q, job_id, phase, reason=""):
    return q.eval(_TRANSITION, 1, state_key(job_id), phase, reason, int(time.time()) + REPORT_TTL)
