"""Messages to the private Discord channel #social-drafts (DISCORD_SOCIAL_WEBHOOK_URL) for the "Social posts" workflow.

    python build/social_discord.py draft <post.json> <base_url> <run_url>       # preview: images + caption + run link
    python build/social_discord.py posted <posted.txt> [outcome]                # the post's links, or why there are none
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import requests


def send(content: str, embeds: list[dict] | None = None) -> None:
    hook = os.environ.get("DISCORD_SOCIAL_WEBHOOK_URL")
    if not hook:
        print("Discord: DISCORD_SOCIAL_WEBHOOK_URL not set, skipping")
        return
    requests.post(hook, timeout=30, json={"username": "Stellenly social", "content": content[:2000],
                                          "embeds": embeds or [], "allowed_mentions": {"parse": []}}).raise_for_status()


if __name__ == "__main__":
    if sys.argv[1:2] == ["draft"] and len(sys.argv) == 5:
        p = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
        base = sys.argv[3].rstrip("/")
        send(f"📝 **New {p['kind']} post for {p['date']}**: {len(p['slides'])} image(s)\n"
             f"🚀 Posting now to Instagram and Facebook (no approval needed): <{sys.argv[4]}>\n\n>>> {p['caption']}",
             [{"image": {"url": f"{base}/{s}"}, "url": sys.argv[4]} for s in p["slides"][:10]])  # same url: one gallery
    elif sys.argv[1:2] == ["posted"] and len(sys.argv) in (3, 4):
        links = Path(sys.argv[2]).read_text(encoding="utf-8").split() if Path(sys.argv[2]).exists() else []
        run = f"{os.environ.get('GITHUB_SERVER_URL')}/{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ.get('GITHUB_RUN_ID')}"
        if sys.argv[3:4] == ["failure"]:  # the posting step itself failed (Meta API error, token, ...)
            send(f"❌ Posting failed, nothing was published. The error is in the run log: <{run}>")
        else:
            send("✅ Posted:\n" + "\n".join(f"<{u}>" for u in links) if links else "ℹ️ Nothing was posted (draft too old).")
    else:
        sys.exit(__doc__)
