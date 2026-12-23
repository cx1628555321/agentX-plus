#!/usr/bin/env python3
"""Shared helpers for EdgePod competition operations suite (init / freeze / restore).

Pure Python 3.9+ standard library so ctrl-01 and LiveOS require zero third-party packages.
Fuses declarative contract, artifact sanitization, separate verifier reward output,
and structured error classification aligned with Harbor Framework concepts.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import ipaddress
import json
import os
import pathlib
import shlex
import stat
import subprocess
import urllib.parse
from typing import Any


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_compact() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_bundle_root(artifacts: list[dict[str, Any]]) -> str:
    lines = [
        f"{item['node']}|{item['kind']}|{item['relpath']}|{item['bytes']}|{item['sha256']}"
        for item in sorted(artifacts, key=lambda x: (x["node"], x["relpath"]))
    ]
    return sha256_bytes("\n".join(lines).encode("utf-8"))


# ---------------------------------------------------------------- Minimal YAML / JSON loader


def _parse_scalar(raw: str) -> Any:
    val = raw.strip()
    if not val:
        return None
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(part) for part in inner.split(",")]
    if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
        return val[1:-1]
    low = val.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in ("null", "~"):
        return None
    try:
        if "." in val:
            return float(val)
        return int(val)
    except ValueError:
        return val


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _parse_yaml_fallback(text: str) -> dict[str, Any]:
    """Indentation-based YAML subset parser covering nested mappings and lists."""
    lines: list[tuple[int, str]] = []
    for raw in text.splitlines():
        cleaned = _strip_comment(raw).rstrip()
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        lines.append((indent, cleaned.strip()))

    def parse_block(index: int, base_indent: int) -> tuple[Any, int]:
        if index >= len(lines):
            return {}, index
        first_indent, first_content = lines[index]
        if first_content.startswith("- "):
            arr: list[Any] = []
            while index < len(lines):
                ind, content = lines[index]
                if ind < base_indent or not content.startswith("- "):
                    break
                if ind > base_indent:
                    break
                item_str = content[2:].strip()
                if ":" in item_str and not (item_str.startswith('"') or item_str.startswith("'")):
                    k, _, v = item_str.partition(":")
                    entry: dict[str, Any] = {k.strip(): _parse_scalar(v) if v.strip() else None}
                    index += 1
                    while index < len(lines) and lines[index][0] > ind:
                        sub_ind, sub_content = lines[index]
                        if ":" in sub_content and not sub_content.startswith("- "):
                            sk, _, sv = sub_content.partition(":")
                            sk = sk.strip()
                            if sv.strip():
                                entry[sk] = _parse_scalar(sv)
                                index += 1
                            else:
                                sub_val, index = parse_block(index + 1, sub_ind + 2)
                                entry[sk] = sub_val
                        else:
                            index += 1
                    arr.append(entry)
                else:
                    arr.append(_parse_scalar(item_str))
                    index += 1
            return arr, index

        mapping: dict[str, Any] = {}
        while index < len(lines):
            ind, content = lines[index]
            if ind < base_indent:
                break
            if ind > base_indent:
                break
            if content.startswith("- "):
                break
            if ":" not in content:
                index += 1
                continue
            k, _, v = content.partition(":")
            key = k.strip()
            v_str = v.strip()
            if v_str:
                mapping[key] = _parse_scalar(v_str)
                index += 1
            else:
                index += 1
                if index < len(lines) and lines[index][0] > ind:
                    child, index = parse_block(index, lines[index][0])
                    mapping[key] = child
                else:
                    mapping[key] = {}
        return mapping, index

    parsed, _ = parse_block(0, 0)
    return parsed if isinstance(parsed, dict) else {}


def load_yaml_or_json(path: pathlib.Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        pass
    try:
        loaded = json.loads(text)
        return loaded if isinstance(loaded, dict) else {}
    except Exception:
        pass
    return _parse_yaml_fallback(text)


# Backward-compatible alias
load_cluster_config = load_yaml_or_json


# ---------------------------------------------------------------- Control-plane state store


class StateStore:
    """Tracks EdgePod slot occupancy and Vault SEALED receipts on ctrl-01."""

    def __init__(self, state_dir: pathlib.Path) -> None:
        self.state_dir = state_dir
        self.state_file = state_dir / "cluster_state.json"
        self.state_dir.mkdir(parents=True, exist_ok=True)

    def read(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {"status": "EMPTY", "current_slot": None, "history": []}
        return json.loads(self.state_file.read_text(encoding="utf-8"))

    def write(self, payload: dict[str, Any]) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.state_file)


def run_step(cmd: list[str], dry_run: bool, label: str) -> None:
    pretty = " ".join(shlex.quote(c) for c in cmd)
    if dry_run:
        print(f"[DRY-RUN] {label}: {pretty}")
        return
    print(f"[EXEC] {label}: {pretty}")
    res = subprocess.run(cmd, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"Step failed ({res.returncode}): {label}")


# ---------------------------------------------------------------- Artifact sanitization (Harbor-aligned)


def audit_artifact_tree(root: pathlib.Path) -> dict[str, Any]:
    """Scan a directory tree for unsafe entries before freeze or restore.

    Rejects:
    - symlinks resolving outside root (escape_symlink)
    - setuid / setgid permission bits (setuid_or_setgid)
    - FIFOs, sockets, and block/char device nodes (special_file)
    """
    resolved_root = root.resolve()
    findings: list[dict[str, str]] = []
    if not root.exists():
        return {"passed": True, "checked_paths": [str(root)], "findings": []}

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        entries = list(dirnames) + list(filenames)
        for name in entries:
            entry = pathlib.Path(dirpath) / name
            rel = str(entry.relative_to(root))
            st = os.lstat(entry)
            mode = st.st_mode

            if stat.S_ISLNK(mode):
                raw_target = os.readlink(entry)
                target_path = (entry.parent / raw_target).resolve()
                try:
                    target_path.relative_to(resolved_root)
                except ValueError:
                    findings.append(
                        {
                            "rule": "escape_symlink",
                            "path": rel,
                            "detail": f"symlink targets outside root: {raw_target}",
                        }
                    )
                continue

            if stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISBLK(mode) or stat.S_ISCHR(mode):
                findings.append(
                    {
                        "rule": "special_file",
                        "path": rel,
                        "detail": "FIFO, socket, or device node is disallowed in competition artifacts",
                    }
                )
                continue

            if mode & (stat.S_ISUID | stat.S_ISGID):
                findings.append(
                    {
                        "rule": "setuid_or_setgid",
                        "path": rel,
                        "detail": f"privileged mode bit detected: {oct(stat.S_IMODE(mode))}",
                    }
                )

    return {
        "passed": len(findings) == 0,
        "checked_paths": [str(root)],
        "findings": findings,
    }


# ---------------------------------------------------------------- Static lint (Harbor-aligned)


def _is_local_or_private_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname
    if not host:
        return False
    if host in ("localhost", "gpu-01", "gpu-02", "agent-01", "ctrl-01"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


def lint_cluster_and_submission(
    cluster_cfg: dict[str, Any],
    submission_cfg: dict[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Static checks for cluster.yaml and optional submission.yaml."""
    issues: list[dict[str, str]] = []

    models = cluster_cfg.get("models") or {}
    if models.get("readonly") is not True:
        issues.append({"rule": "models-not-readonly", "detail": "models.readonly 必须为 true"})

    verifier = cluster_cfg.get("verifier") or {}
    if verifier.get("environment_mode") != "separate":
        issues.append(
            {
                "rule": "shared-verifier-disallowed",
                "detail": "verifier.environment_mode 必须为 separate（独立于选手三机的控制面核验）",
            }
        )

    audit_net = (cluster_cfg.get("network_policies") or {}).get("audit") or {}
    if not audit_net:
        issues.append({"rule": "audit-net-missing", "detail": "缺少 network_policies.audit（正式评测的外联检测策略）"})
    else:
        if audit_net.get("deny_uplink") is not False:
            issues.append({"rule": "audit-net-blocks-uplink",
                           "detail": "network_policies.audit.deny_uplink 配置与 audit 策略定义不符"})
        if not audit_net.get("allowed_hosts"):
            issues.append({"rule": "audit-net-missing-allowlist",
                           "detail": "network_policies.audit.allowed_hosts 至少包含计量网关与检索网关地址"})

    nodes = cluster_cfg.get("nodes") or {}
    if not nodes:
        issues.append({"rule": "missing-nodes", "detail": "cluster.yaml 缺少 nodes 定义"})
    for name, node in nodes.items():
        if node.get("role") == "gpu":
            excl = set(node.get("exclude_paths") or [])
            if "/mnt/models" not in excl or "/mnt/kvcache" not in excl:
                issues.append(
                    {
                        "rule": "missing-kvcache-exclude",
                        "detail": f"GPU 节点 {name} 的 exclude_paths 必须包含 /mnt/models 与 /mnt/kvcache",
                    }
                )

    if submission_cfg is not None:
        if submission_cfg.get("schema_version") != "gaac-submission/1":
            issues.append(
                {
                    "rule": "invalid-submission-schema",
                    "detail": "submission.yaml 的 schema_version 必须为 gaac-submission/1",
                }
            )
        inf = submission_cfg.get("inference") or {}
        if not inf.get("served_model_name"):
            issues.append({"rule": "missing-served-model", "detail": "inference.served_model_name 不能为空"})
        base_url = str(inf.get("base_url") or "")
        if not base_url or not _is_local_or_private_url(base_url):
            issues.append(
                {
                    "rule": "external-inference-endpoint",
                    "detail": f"inference.base_url 必须指向集群内网推理地址，当前值：{base_url!r}",
                }
            )
        hc = inf.get("healthcheck") or {}
        hc_url = str(hc.get("url") or inf.get("health_url") or "")
        if not hc_url or not _is_local_or_private_url(hc_url):
            issues.append(
                {
                    "rule": "external-healthcheck-endpoint",
                    "detail": f"inference.healthcheck.url 必须指向集群内网地址，当前值：{hc_url!r}",
                }
            )
        agent = submission_cfg.get("agent") or {}
        if str(agent.get("user") or "").lower() == "root":
            issues.append({"rule": "root-agent", "detail": "agent.user 禁止设为 root，必须使用非特权参赛账号"})
        repo_dir = str(agent.get("repo_dir") or "")
        run_task = str(agent.get("run_task_bin") or "")
        if not repo_dir or not run_task or not run_task.startswith(repo_dir.rstrip("/") + "/"):
            issues.append(
                {
                    "rule": "invalid-run-task-path",
                    "detail": f"agent.run_task_bin ({run_task!r}) 必须位于 agent.repo_dir ({repo_dir!r}) 之下",
                }
            )

    return issues


# ---------------------------------------------------------------- Error policy (Harbor-aligned)

ERROR_POLICIES: dict[str, dict[str, Any]] = {
    # Infrastructure / environment errors: retryable, do not grade, reward invalid
    "PreRestoreInitError": {"category": "infrastructure", "should_retry": True, "should_grade": False, "has_valid_reward": False},
    "LiveOSBootTimeoutError": {"category": "infrastructure", "should_retry": True, "should_grade": False, "has_valid_reward": False},
    "DiskRestoreError": {"category": "infrastructure", "should_retry": True, "should_grade": False, "has_valid_reward": False},
    "HardwareMismatchError": {"category": "infrastructure", "should_retry": True, "should_grade": False, "has_valid_reward": False},
    "VerifierTimeoutError": {"category": "infrastructure", "should_retry": True, "should_grade": False, "has_valid_reward": False},
    # Contestant runtime errors: no retry, grade as-is, reward valid (counts as 0)
    "InferenceStartError": {"category": "contestant", "should_retry": False, "should_grade": True, "has_valid_reward": True},
    "HealthcheckFailedError": {"category": "contestant", "should_retry": False, "should_grade": True, "has_valid_reward": True},
    "CachedTokensMissingError": {"category": "contestant", "should_retry": False, "should_grade": True, "has_valid_reward": True},
    "EvalRunnerNonZeroExit": {"category": "contestant", "should_retry": False, "should_grade": True, "has_valid_reward": True},
    "PreflightFailedError": {"category": "contestant", "should_retry": False, "should_grade": True, "has_valid_reward": True},
    # 验收未通过或缺报告：退回修订，不进入冻结
    "AcceptanceMissingError": {"category": "contestant", "should_retry": False, "should_grade": False, "has_valid_reward": False},
    "AcceptanceNotPassedError": {"category": "contestant", "should_retry": False, "should_grade": False, "has_valid_reward": False},
    # Integrity / security / contract violations: block immediately, escalate to committee
    "BundleTamperedError": {"category": "integrity", "should_retry": False, "should_grade": False, "has_valid_reward": False},
    "BundleNotSealedError": {"category": "integrity", "should_retry": False, "should_grade": False, "has_valid_reward": False},
    "ArtifactUnsafeError": {"category": "integrity", "should_retry": False, "should_grade": False, "has_valid_reward": False},
    "LintValidationError": {"category": "integrity", "should_retry": False, "should_grade": False, "has_valid_reward": False},
    "UnfrozenClearBlockedError": {"category": "integrity", "should_retry": False, "should_grade": False, "has_valid_reward": False},
}


def classify_error(error_type: str, message: str) -> dict[str, Any]:
    policy = ERROR_POLICIES.get(
        error_type,
        {"category": "infrastructure", "should_retry": True, "should_grade": False, "has_valid_reward": False},
    )
    return {
        "error_type": error_type,
        "category": policy["category"],
        "should_retry": policy["should_retry"],
        "should_grade": policy["should_grade"],
        "has_valid_reward": policy["has_valid_reward"],
        "message": message,
    }


# ---------------------------------------------------------------- Trial archive writer


def clear_stale_reward_files(verifier_dir: pathlib.Path) -> None:
    """Delete any pre-existing reward.json / reward.txt before verifier execution."""
    for name in ("reward.json", "reward.txt"):
        target = verifier_dir / name
        if target.exists():
            target.unlink()


def write_json(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
