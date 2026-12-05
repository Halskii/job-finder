import os

# The tests answer for Claude themselves. Whatever the config.yaml of whoever runs them says (it may say `claude_backend: plan`), they stay on
# the API path with its stand-in clients and never start the real Claude Code program. tests/test_claudecli.py tests the plan path with a stand-in.
os.environ["CLAUDE_BACKEND"] = "api"
