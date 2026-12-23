"""Generate paired transport-smoke rows: 12 requests per scenario/concurrency."""

import json
import sys


def rows():
    for group in ("short", "prefix"):
        for concurrency in (1, 4):
            for episode in range(4):
                key = f"{group}-c{concurrency}-episode{episode}"
                prefix = (f"Record {key} tells how a cartographer catalogued a river. "
                          + "The paper map marks the harbour, the bridge, the market and two quiet roads. " * 22)
                for turn in range(1, 4):
                    prompt = (
                        f"Case {key}, turn {turn}. Describe a lantern at the harbour in one sentence."
                        if group == "short" else prefix + f"Note {turn}: Describe what happens at the crossing."
                    )
                    yield {
                        "id": f"{key}-turn{turn}", "group": group, "variant": group,
                        "action": "send_budget_hit", "turn": turn, "episode_key": key,
                        "concurrency": concurrency, "repeat": 1, "output_tokens_target": 16,
                        "input_tokens_target": 0, "shared_prefix_tokens": 0, "prompt": prompt,
                    }


if __name__ == "__main__":
    for row in rows():
        sys.stdout.write(json.dumps(row, ensure_ascii=False) + "\n")
