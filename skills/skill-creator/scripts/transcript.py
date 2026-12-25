"""Prints one conversation as an eval grader reads it: the task, tool calls, tool errors and answers.

Usage: transcript.py <conversation_id>"""
import sys

from pris.channels.skill_eval import transcript

if len(sys.argv) != 2:
    sys.exit(__doc__)
text = transcript(sys.argv[1])
if not text:
    sys.exit(f"no conversation {sys.argv[1]!r}, or it has no events")
print(text)
