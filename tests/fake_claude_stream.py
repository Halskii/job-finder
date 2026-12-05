"""A stand-in for `claude -p --input-format stream-json --output-format stream-json`: for each user message on stdin it prints a result event.
The first answers READY, later ones answer as FAKE_STREAM_LATER says."""
import json
import os
import sys

n = 0
for line in sys.stdin:
    if not line.strip():
        continue
    n += 1
    msg = json.loads(line)["message"]["content"][0]["text"]
    if os.environ.get("FAKE_STREAM_DIE") and n == 2:
        sys.exit(3)
    print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
    answer = ({"status": "ready_for_review", "reason": "last page"} if n == 1 else {"state": os.environ.get("FAKE_STREAM_LATER", "submitted"), "evidence": "Thank you"})
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "```json\n" + json.dumps(answer) + "\n```", "echo": msg[:20]}), flush=True)
