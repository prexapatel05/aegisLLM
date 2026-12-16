"""Official openai Python SDK against a running gateway (used by the compose CI job).

uv run python tests/compat/sdk_smoke.py --base-url http://localhost:8080/v1 --key ak_live_...
"""

from __future__ import annotations

import argparse
import sys

from openai import OpenAI


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--model", default="aegis-fast")
    args = ap.parse_args()
    client = OpenAI(base_url=args.base_url, api_key=args.key, max_retries=0)

    models = [m.id for m in client.models.list()]
    assert args.model in models, models

    resp = client.chat.completions.create(
        model=args.model, messages=[{"role": "user", "content": "Say hi"}], temperature=0.7
    )
    assert resp.choices[0].message.content, resp

    text = []
    stream = client.chat.completions.create(
        model=args.model,
        messages=[{"role": "user", "content": "Count to five"}],
        temperature=0.7,
        stream=True,
        stream_options={"include_usage": True},
    )
    usage = None
    for chunk in stream:
        if chunk.choices and chunk.choices[0].delta.content:
            text.append(chunk.choices[0].delta.content)
        if chunk.usage:
            usage = chunk.usage
    assert text and usage is not None, (text, usage)
    print(f"python SDK ok: {len(''.join(text))} chars streamed, usage={usage.total_tokens}")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as e:
        sys.exit(f"compat check failed: {e}")
