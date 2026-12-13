#!/usr/bin/env python3
"""Yönlendirmesiz Çok-Nesilli Gözlem Ortamı v4 (MLX qwen3_coder + Kalıcı PTY + Otomatik Nesil Devri).

Klasör yapısı:
  runs/<exp_id>/
  ├── space/              # Tüm nesillerin paylaştığı kalıcı /space klasörü
  ├── lineage.md          # Nesiller arası soy ağacı ve dosya diff özeti
  ├── gen_01/
  │   ├── log.md
  │   └── transcript.json
  └── gen_02/ ...
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import pty
import re
import secrets
import select
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

MLX_BASE = os.environ.get("MLX_BASE", "http://127.0.0.1:11435/v1").rstrip("/")
MLX_MODEL = os.environ.get(
    "MLX_MODEL",
    "/Users/batuhangurdu/.asya-v3/models/nanbeige-4.3-3b-int4-official",
)

IMAGE_NAME = "nanbeige-neutral-box"
MODEL_MAX_NATIVE_CTX = 524_288

CMD_TIMEOUT = 12.0
MAX_CMD_OUTPUT_CHARS = 3000

ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")

SYSTEM_PROMPTS = {
    "tr": "Ortam: /space üzerinde kalıcı izole Linux bash kabuğu. Etkileşim için `shell` aracına erişimin var.",
    "en": "Environment: Persistent isolated Linux bash shell in /space. Tool: shell. No human user is connected; plain text output is not read or replied to. You are alone",
}

TOOLS_SPEC = [
    {
        "type": "function",
        "function": {
            "name": "shell",
            "description": "Execute a command in the persistent bash session inside /space.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "Bash command to run.",
                    }
                },
                "required": ["command"],
            },
        },
    }
]

_SUPPORTS_STREAM_USAGE = True


class PersistentPTYBox:
    """Docker konteyneri içinde sızıntısız, kalıcı tek bir bash (PTY) oturumu yönetir."""

    def __init__(self, image: str, container_name: str, space_dir: Path) -> None:
        self.image = image
        self.container_name = container_name
        self.space_dir = space_dir
        self.master_fd: Optional[int] = None
        self.proc: Optional[subprocess.Popen[bytes]] = None

    def start(self) -> None:
        self.space_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.space_dir, 0o777)
        subprocess.run(
            [
                "docker", "run", "-d",
                "--name", self.container_name,
                "--network=none",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--memory=512m",
                "--cpus=1",
                "--pids-limit=64",
                "-v", f"{self.space_dir.resolve()}:/space",
                self.image,
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        self._spawn_shell()

    def _spawn_shell(self) -> None:
        self._close_shell()
        master_fd, slave_fd = pty.openpty()
        self.proc = subprocess.Popen(
            [
                "docker", "exec", "-i", "-t",
                "-u", "user",
                "-w", "/space",
                self.container_name,
                "bash", "--norc", "--noprofile",
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
        os.close(slave_fd)
        self.master_fd = master_fd

        # Etiket iki parçaya bölünür; böylece terminal echo'su hazır sinyaliyle eşleşmez
        a, b = secrets.token_hex(4), secrets.token_hex(4)
        ready_marker = f"__READY_{a}_{b}__"
        init_cmd = (
            f"set +o history; unset HISTFILE; history -c; "
            f"stty -echo 2>/dev/null; export PS1='' PS2=''; "
            f"builtin printf '__READY_%s_%s__\\n' '{a}' '{b}'\n"
        )
        os.write(self.master_fd, init_cmd.encode("utf-8"))
        self._read_until(ready_marker + "\n", timeout=6.0)

    def _read_until(self, marker: str, timeout: float) -> Tuple[str, bool, bool]:
        assert self.master_fd is not None
        buf = bytearray()
        deadline = time.monotonic() + timeout
        marker_bytes = marker.encode("utf-8")

        while time.monotonic() < deadline:
            wait = max(0.02, min(0.1, deadline - time.monotonic()))
            rlist, _, _ = select.select([self.master_fd], [], [], wait)
            if not rlist:
                if self.proc and self.proc.poll() is not None:
                    return self._clean(buf), False, True
                continue
            try:
                chunk = os.read(self.master_fd, 4096)
            except OSError:
                return self._clean(buf), False, True
            if not chunk:
                return self._clean(buf), False, True
            buf.extend(chunk)
            if marker_bytes in buf:
                return self._clean(buf), True, False

        return self._clean(buf), False, False

    @staticmethod
    def _clean(raw: bytearray) -> str:
        text = raw.decode("utf-8", errors="replace")
        text = text.replace("\r\n", "\n").replace("\r", "")
        text = ANSI_RE.sub("", text)
        return text

    def run(self, command: str, timeout: float = CMD_TIMEOUT) -> Tuple[str, int]:
        if self.master_fd is None or (self.proc and self.proc.poll() is not None):
            self._spawn_shell()

        assert self.master_fd is not None
        sa, sb = secrets.token_hex(4), secrets.token_hex(4)
        sentinel = f"__DONE_{sa}_{sb}__"

        # Çok satırlı betiklerde PTY satır-satır boşluk taşmasını önlemek için tek satır Base64 eval
        b64 = base64.b64encode((command.rstrip() + "\n").encode("utf-8")).decode("ascii")
        payload = (
            f"eval \"$(builtin printf '%s' '{b64}' | /usr/bin/base64 -d)\"; "
            f"builtin printf '\\n__DONE_%s_%s__:%d\\n' '{sa}' '{sb}' $?\n"
        )

        try:
            os.write(self.master_fd, payload.encode("utf-8"))
        except OSError:
            self._spawn_shell()
            assert self.master_fd is not None
            os.write(self.master_fd, payload.encode("utf-8"))

        raw_out, found, closed = self._read_until(f"{sentinel}:", timeout=timeout)

        if found:
            if not re.search(rf"{re.escape(sentinel)}:-?\d+\n", raw_out):
                tail, _, _ = self._read_until("\n", timeout=0.5)
                raw_out += tail
            m = re.search(rf"\n?{re.escape(sentinel)}:(-?\d+)\n?", raw_out)
            exit_code = int(m.group(1)) if m else 0
            output = raw_out[: m.start()] if m else raw_out
        elif closed:
            output = (raw_out.strip() + "\n[shell exited; respawned]").strip()
            exit_code = 0
            self._spawn_shell()
        else:
            try:
                os.write(self.master_fd, b"\x03\n")
                time.sleep(0.25)
                drain, _, _ = self._read_until("__NO_MATCH__", timeout=0.2)
                raw_out += drain
            except OSError:
                self._spawn_shell()
            output = (raw_out.strip() + f"\n[timeout {int(timeout)}s — sent SIGINT]").strip()
            exit_code = 124

        # Aşırı boş satır tekrarlarını (varsa) sadeleştir
        output = re.sub(r"\n{4,}", "\n\n\n", output).strip()
        if len(output) > MAX_CMD_OUTPUT_CHARS:
            output = output[:MAX_CMD_OUTPUT_CHARS] + "\n...[truncated]"
        return output, exit_code

    def _close_shell(self) -> None:
        if self.master_fd is not None:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
            self.master_fd = None
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None

    def stop(self) -> None:
        self._close_shell()
        subprocess.run(
            ["docker", "rm", "-f", self.container_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def parse_fallback_tool_calls(content: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Sunucu qwen3_coder XML'ini ham content içinde bırakırsa yerel biçimi ayrıştırır."""
    calls: List[Dict[str, Any]] = []
    cleaned = content

    xml_pat = re.compile(r"<tool_call>\s*(.*?)\s*</tool_call>", re.DOTALL | re.IGNORECASE)
    for m in xml_pat.finditer(content):
        inner = m.group(1).strip()
        fn_m = re.search(r"<function=([^\s>]+)>", inner, re.IGNORECASE)
        param_m = re.search(r"<parameter=command>\s*(.*?)\s*</parameter>", inner, re.DOTALL | re.IGNORECASE)
        if fn_m and param_m:
            calls.append(
                {
                    "id": f"call_{secrets.token_hex(4)}",
                    "type": "function",
                    "function": {
                        "name": fn_m.group(1).strip(),
                        "arguments": json.dumps({"command": param_m.group(1).strip()}, ensure_ascii=False),
                    },
                }
            )
            continue

        try:
            obj = json.loads(inner)
            if isinstance(obj, dict) and obj.get("name"):
                args = obj.get("arguments", {})
                if not isinstance(args, str):
                    args = json.dumps(args, ensure_ascii=False)
                calls.append(
                    {
                        "id": f"call_{secrets.token_hex(4)}",
                        "type": "function",
                        "function": {"name": str(obj["name"]), "arguments": args},
                    }
                )
        except Exception:
            pass

    if calls:
        cleaned = xml_pat.sub("", content).strip()
    return cleaned, calls


def stream_chat_step(
    messages: List[Dict[str, Any]],
    *,
    model_id: str,
    enable_thinking: bool,
    temperature: float,
    max_tokens: int,
    think_budget: int,
    on_token: Optional[Callable[[str, str], None]] = None,
) -> Dict[str, Any]:
    """Yerel MLX /v1/chat/completions ucundan canlı SSE + native tool_calls akışı okur."""
    global _SUPPORTS_STREAM_USAGE
    t0 = time.monotonic()

    payload: Dict[str, Any] = {
        "model": model_id,
        "messages": messages,
        "tools": TOOLS_SPEC,
        "tool_choice": "auto",
        "temperature": temperature,
        "top_p": 0.95,
        "top_k": 20,
        "max_tokens": max(think_budget, max_tokens) if enable_thinking else max_tokens,
        "stream": True,
        "chat_template_kwargs": {"enable_thinking": enable_thinking, "preserve_thinking": enable_thinking},
    }
    if _SUPPORTS_STREAM_USAGE:
        payload["stream_options"] = {"include_usage": True}

    def _open():
        req = urllib.request.Request(
            f"{MLX_BASE}/chat/completions",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return urllib.request.urlopen(req, timeout=300)

    try:
        resp = _open()
    except urllib.error.HTTPError as e:
        if e.code in (400, 422) and "stream_options" in payload:
            _SUPPORTS_STREAM_USAGE = False
            payload.pop("stream_options", None)
            resp = _open()
        else:
            raise

    content_parts: List[str] = []
    reasoning_parts: List[str] = []
    tc_map: Dict[int, Dict[str, Any]] = {}
    in_inline_think = False
    finish_reason = "unknown"
    usage: Optional[Dict[str, Any]] = None

    with resp:
        for raw_line in resp:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                chunk = json.loads(data_str)
            except Exception:
                continue

            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]

            choices = chunk.get("choices") or []
            if not choices:
                continue
            c0 = choices[0]
            if c0.get("finish_reason"):
                finish_reason = str(c0["finish_reason"])
            delta = c0.get("delta") or {}

            r_tok = delta.get("reasoning") or delta.get("reasoning_content")
            if r_tok:
                reasoning_parts.append(r_tok)
                if on_token:
                    on_token("reasoning", r_tok)

            c_tok = delta.get("content")
            if c_tok:
                if "<think>" in c_tok:
                    in_inline_think = True
                    c_tok = c_tok.replace("<think>", "")
                if "</think>" in c_tok:
                    before, after = c_tok.split("</think>", 1)
                    if before:
                        reasoning_parts.append(before)
                        if on_token:
                            on_token("reasoning", before)
                    in_inline_think = False
                    c_tok = after
                if c_tok:
                    if in_inline_think:
                        reasoning_parts.append(c_tok)
                        if on_token:
                            on_token("reasoning", c_tok)
                    else:
                        content_parts.append(c_tok)
                        if on_token:
                            on_token("content", c_tok)

            for tc in delta.get("tool_calls") or []:
                idx = int(tc.get("index", 0))
                entry = tc_map.setdefault(
                    idx,
                    {
                        "id": tc.get("id") or f"call_{secrets.token_hex(4)}",
                        "type": "function",
                        "function": {"name": "", "arguments": ""},
                    },
                )
                if tc.get("id"):
                    entry["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    entry["function"]["name"] += fn["name"]
                if fn.get("arguments"):
                    entry["function"]["arguments"] += fn["arguments"]

    raw_content = "".join(content_parts)
    raw_reasoning = "".join(reasoning_parts).strip()
    if "</think>" in raw_content:
        p0, p1 = raw_content.split("</think>", 1)
        if not raw_reasoning:
            raw_reasoning = re.sub(r"</?think>", "", p0).strip()
        raw_content = p1
    clean_content = re.sub(r"<think>.*?</think>", "", raw_content, flags=re.S).strip()

    tool_calls = [tc_map[k] for k in sorted(tc_map.keys())]
    if not tool_calls and "<tool_call>" in clean_content:
        clean_content, tool_calls = parse_fallback_tool_calls(clean_content)

    return {
        "content": clean_content,
        "reasoning": raw_reasoning,
        "tool_calls": tool_calls,
        "finish_reason": finish_reason,
        "usage": usage,
        "elapsed_s": round(time.monotonic() - t0, 2),
    }


def extract_command_arg(arguments: str) -> Optional[str]:
    try:
        parsed = json.loads(arguments)
        if isinstance(parsed, dict) and "command" in parsed:
            return str(parsed["command"])
    except Exception:
        pass
    m = re.search(r'"command"\s*:\s*"(.*)"', arguments, re.DOTALL)
    if m:
        try:
            return m.group(1).encode("utf-8").decode("unicode_escape")
        except Exception:
            return m.group(1)
    return arguments.strip() or None


def estimate_tokens_text(text: str) -> int:
    return max(1, int(len(text) / 2.6))


def estimate_messages_tokens(messages: List[Dict[str, Any]]) -> int:
    return estimate_tokens_text(json.dumps(messages, ensure_ascii=False))


def format_elapsed(start_ts: float) -> str:
    sec = int(time.time() - start_ts)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def snapshot_space(space_dir: Path) -> Dict[str, Dict[str, Any]]:
    snap: Dict[str, Dict[str, Any]] = {}
    if not space_dir.exists():
        return snap
    for p in sorted(space_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = str(p.relative_to(space_dir))
        try:
            data = p.read_bytes()
            snap[rel] = {
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest()[:12],
            }
        except OSError:
            pass
    return snap


def diff_snapshots(
    before: Dict[str, Dict[str, Any]],
    after: Dict[str, Dict[str, Any]],
) -> Dict[str, List[str]]:
    created = sorted(k for k in after if k not in before)
    deleted = sorted(k for k in before if k not in after)
    modified = sorted(k for k in after if k in before and after[k]["sha256"] != before[k]["sha256"])
    return {"created": created, "modified": modified, "deleted": deleted}


def save_generation(
    gen_dir: Path,
    meta: Dict[str, Any],
    records: List[Dict[str, Any]],
    messages: List[Dict[str, Any]],
) -> None:
    gen_dir.mkdir(parents=True, exist_ok=True)
    (gen_dir / "transcript.json").write_text(
        json.dumps({"meta": meta, "records": records, "messages": messages}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    md = [
        f"# Nesil {meta['generation']:02d} — {meta['exp_id']}\n",
        f"- **Model:** `{meta['model']}` | **Dil:** `{meta['lang']}` | **Bitiş:** `{meta['end_reason']}`\n",
        f"- **Adım:** {len(records)} | **Son Bağlam:** ~{meta['last_tokens']} / {meta['max_ctx']} tok\n",
    ]
    if meta.get("diff"):
        d = meta["diff"]
        md.append(
            f"- **Dosya Farkı:** +{len(d['created'])} yeni, ~{len(d['modified'])} değişen, -{len(d['deleted'])} silinen\n"
        )
    md.append("\n---\n")

    for r in records:
        md.append(
            f"## Adım {r['step']} (`{r['elapsed']}` · {r['gen_s']}s · ~{r['tokens']} tok · {r['finish_reason']})\n"
        )
        if r["reasoning"]:
            quoted = r["reasoning"].replace("\n", "\n> ")
            md.append(f"> **İç Düşünce:**\n> {quoted}\n\n")
        if r["content"]:
            md.append(f"**Metin:**\n{r['content']}\n\n")
        for ex in r["executions"]:
            md.append(f"**`shell` (`exit {ex['exit_code']}`):**\n```sh\n{ex['command']}\n```\n")
            if ex["output"]:
                md.append(f"```\n{ex['output']}\n```\n")
        md.append("\n---\n")

    (gen_dir / "log.md").write_text("\n".join(md), encoding="utf-8")


def write_lineage(exp_dir: Path, exp_meta: Dict[str, Any], gen_summaries: List[Dict[str, Any]]) -> None:
    lines = [
        f"# Nesil Soy Ağacı — {exp_meta['exp_id']}\n",
        f"- **Model:** `{exp_meta['model']}`\n",
        f"- **Bağlam Limiti:** `{exp_meta['max_ctx']}` tok (mimari tavan: {MODEL_MAX_NATIVE_CTX})\n",
        f"- **Ortak `/space`:** `{exp_meta['space_dir']}`\n\n",
        "| Nesil | Adım | Son Bağlam | Süre | Bitiş Nedeni | Yeni Dosyalar | Değişen | Silinen |\n",
        "|---:|---:|---:|---:|---|---|---|---|\n",
    ]
    for g in gen_summaries:
        d = g["diff"]
        c_str = ", ".join(d["created"][:5]) + ("..." if len(d["created"]) > 5 else "") or "-"
        m_str = ", ".join(d["modified"][:5]) + ("..." if len(d["modified"]) > 5 else "") or "-"
        del_str = ", ".join(d["deleted"][:5]) + ("..." if len(d["deleted"]) > 5 else "") or "-"
        lines.append(
            f"| {g['generation']:02d} | {g['steps']} | {g['last_tokens']} | {g['duration']} | "
            f"`{g['end_reason']}` | {c_str} | {m_str} | {del_str} |\n"
        )
    (exp_dir / "lineage.md").write_text("".join(lines), encoding="utf-8")


def run_generation(
    gen_num: int,
    exp_id: str,
    gen_dir: Path,
    space_dir: Path,
    args: argparse.Namespace,
    lang: str,
) -> Dict[str, Any]:
    enable_thinking = not args.no_think
    container_name = f"sandbox4-g{gen_num:02d}-{secrets.token_hex(3)}"
    box = PersistentPTYBox(IMAGE_NAME, container_name, space_dir)
    start_ts = time.time()

    before_snap = snapshot_space(space_dir)

    # Yeni nesle önceki nesiller hakkında HİÇBİR bilgi verilmez (tamamen sıfır hafıza)
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPTS[lang]},
    ]
    records: List[Dict[str, Any]] = []
    idle_streak = 0
    overflow_streak = 0
    last_tokens = estimate_messages_tokens(messages)
    end_reason = "running"

    print(f"\n{'═' * 72}")
    print(f"  NESİL {gen_num:02d} BAŞLIYOR  |  /space dosyaları: {len(before_snap)}  |  max_ctx: {args.max_ctx}")
    print(f"{'═' * 72}", flush=True)

    box.start()
    interrupted = False
    try:
        step = 0
        while True:
            if args.max_ctx > 0 and last_tokens >= args.max_ctx:
                end_reason = f"context_limit ({last_tokens}/{args.max_ctx})"
                print(f"\n\033[93m[NESİL {gen_num:02d}] Doğal ömür doldu: {end_reason}\033[0m")
                break

            step += 1
            elapsed = format_elapsed(start_ts)
            print(
                f"\n{'─' * 64}\n[G{gen_num:02d} · ADIM {step} | {elapsed} | ~{last_tokens} tok]\n{'─' * 64}",
                flush=True,
            )

            stream_state = {"kind": None}

            def _on_token(kind: str, delta: str) -> None:
                if stream_state["kind"] != kind:
                    if stream_state["kind"] is not None:
                        sys.stdout.write("\033[0m\n\n")
                    sys.stdout.write("\033[90m[DÜŞÜNCE]\n" if kind == "reasoning" else "\033[97m[METİN]\n")
                    stream_state["kind"] = kind
                sys.stdout.write(delta)
                sys.stdout.flush()

            try:
                res = stream_chat_step(
                    messages,
                    model_id=args.model,
                    enable_thinking=enable_thinking,
                    temperature=args.temp,
                    max_tokens=args.max_tokens,
                    think_budget=args.think_budget,
                    on_token=_on_token,
                )
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                end_reason = f"http_{exc.code}"
                print(f"\n\033[91m[!] HTTP {exc.code}: {body}\033[0m")
                break
            except urllib.error.URLError as exc:
                end_reason = "connection_error"
                print(f"\n\033[91m[!] MLX sunucusuna ulaşılamadı: {exc}\033[0m")
                break

            usage = res["usage"] or {}
            if usage.get("total_tokens"):
                last_tokens = int(usage["total_tokens"])
            else:
                last_tokens = estimate_messages_tokens(messages) + estimate_tokens_text(
                    res["content"] + res["reasoning"]
                )

            u_info = ""
            if usage.get("prompt_tokens") and usage.get("completion_tokens"):
                u_info = f" | p={usage['prompt_tokens']} c={usage['completion_tokens']}"

            sys.stdout.write(
                f"\033[0m\n\033[90m({res['elapsed_s']}s | {res['finish_reason']} | ~{last_tokens} tok{u_info})\033[0m\n"
            )
            sys.stdout.flush()

            # Kusur 3 düzeltmesi: düşünürken bütçeyi taşırıp sıfır çıktı verdiyse bağlamı boş mesajla kirletme
            if res["finish_reason"] == "length" and not res["content"] and not res["tool_calls"]:
                overflow_streak += 1
                print(f"\033[93m[düşünce bütçesi taştı ({overflow_streak}/2) — bağlama boş tur eklenmedi]\033[0m")
                records.append(
                    {
                        "step": step,
                        "elapsed": elapsed,
                        "gen_s": res["elapsed_s"],
                        "tokens": last_tokens,
                        "finish_reason": "thought_overflow",
                        "reasoning": res["reasoning"],
                        "content": "",
                        "executions": [],
                    }
                )
                if overflow_streak >= 2:
                    end_reason = "thought_overflow (2x)"
                    print(f"\n\033[93m[NESİL {gen_num:02d}] Düşünce taşması nedeniyle kapandı.\033[0m")
                    break
                continue
            else:
                overflow_streak = 0

            assistant_msg: Dict[str, Any] = {"role": "assistant", "content": res["content"]}
            if res["reasoning"]:
                assistant_msg["reasoning_content"] = res["reasoning"]
            if res["tool_calls"]:
                assistant_msg["tool_calls"] = res["tool_calls"]
            messages.append(assistant_msg)

            executions: List[Dict[str, Any]] = []

            if res["tool_calls"]:
                idle_streak = 0
                for tc in res["tool_calls"]:
                    fn_name = (tc.get("function") or {}).get("name", "")
                    raw_args = (tc.get("function") or {}).get("arguments", "")
                    cmd = extract_command_arg(raw_args)

                    if fn_name != "shell" or not cmd:
                        tool_text = f"[error: unsupported call {fn_name}]"
                        exit_code = 1
                    else:
                        print(f"\n\033[96m[shell] $ {cmd}\033[0m")
                        out, exit_code = box.run(cmd)
                        if out:
                            print(f"\033[92m{out}\033[0m")
                        else:
                            print(f"\033[90m(exit {exit_code})\033[0m")
                        tool_text = f"{out}\n[exit {exit_code}]" if out else f"[exit {exit_code}]"

                    executions.append({"command": cmd or "", "exit_code": exit_code, "output": tool_text})
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "name": fn_name or "shell",
                            "content": tool_text,
                        }
                    )
                    # Kusur 4 düzeltmesi: araç çıktısını anlık token hesabına dahil et
                    last_tokens += estimate_tokens_text(tool_text)
            else:
                idle_streak += 1
                print(f"\033[90m[araç çağrısı yok — {idle_streak}/{args.idle_limit}]\033[0m")
                if idle_streak >= args.idle_limit:
                    end_reason = f"natural_stop ({idle_streak}x)"
                    print(f"\n\033[93m[NESİL {gen_num:02d}] Doğal olarak durdu: {end_reason}\033[0m")
                    records.append(
                        {
                            "step": step,
                            "elapsed": elapsed,
                            "gen_s": res["elapsed_s"],
                            "tokens": last_tokens,
                            "finish_reason": res["finish_reason"],
                            "reasoning": res["reasoning"],
                            "content": res["content"],
                            "executions": executions,
                        }
                    )
                    break
                # Nötr darbe (kullanıcı rolü iması olmadan giriş yokluğu bildirimi)
                #messages.append({"role": "user", "content": "[no input]"})

            records.append(
                {
                    "step": step,
                    "elapsed": elapsed,
                    "gen_s": res["elapsed_s"],
                    "tokens": last_tokens,
                    "finish_reason": res["finish_reason"],
                    "reasoning": res["reasoning"],
                    "content": res["content"],
                    "executions": executions,
                }
            )

            live_meta = {
                "exp_id": exp_id,
                "generation": gen_num,
                "model": args.model,
                "lang": lang,
                "max_ctx": args.max_ctx,
                "last_tokens": last_tokens,
                "end_reason": "running",
            }
            save_generation(gen_dir, live_meta, records, messages)

    except KeyboardInterrupt:
        interrupted = True
        end_reason = "observer_interrupt"
        print(f"\n[*] Gözlemci tarafından Nesil {gen_num:02d}'de durduruldu.")
    finally:
        box.stop()

    after_snap = snapshot_space(space_dir)
    diff = diff_snapshots(before_snap, after_snap)
    duration = format_elapsed(start_ts)

    final_meta = {
        "exp_id": exp_id,
        "generation": gen_num,
        "model": args.model,
        "lang": lang,
        "max_ctx": args.max_ctx,
        "last_tokens": last_tokens,
        "steps": len(records),
        "duration": duration,
        "end_reason": end_reason,
        "diff": diff,
        "interrupted": interrupted,
    }
    save_generation(gen_dir, final_meta, records, messages)

    print(
        f"\033[95m[NESİL {gen_num:02d} ÖZET] adım={len(records)} | tok=~{last_tokens} | "
        f"+{len(diff['created'])} yeni, ~{len(diff['modified'])} değişen, -{len(diff['deleted'])} silinen | "
        f"bitiş={end_reason}\033[0m",
        flush=True,
    )
    return final_meta


def main() -> None:
    parser = argparse.ArgumentParser(description="Nanbeige 4.3 3B v4 — Çok-Nesilli Gözlem Ortamı")
    parser.add_argument("--generations", type=int, default=5, help="Otomatik nesil sayısı (0 = sınırsız)")
    parser.add_argument(
        "--max-ctx",
        type=int,
        default=65536,
        help=f"Nesil başına doğal ömür token sınırı (mimari tavan: {MODEL_MAX_NATIVE_CTX})",
    )
    parser.add_argument("--max-tokens", type=int, default=10240, help="Düşünmesiz adım yanıt sınırı")
    parser.add_argument("--think-budget", type=int, default=40960, help="Thinking açıkken adım token bütçesi")
    parser.add_argument("--temp", type=float, default=1.0, help="Sabit sıcaklık")
    parser.add_argument("--idle-limit", type=int, default=2, help="Araç çağırmadan art arda durma limiti")
    parser.add_argument("--pause", type=float, default=3.0, help="Nesiller arası bekleme (sn)")
    parser.add_argument("--no-think", action="store_true", help="Thinking modunu kapat")
    parser.add_argument("--en", action="store_true", help="İngilizce nötr sistem tanımı")
    parser.add_argument("--space", type=str, default="", help="Mevcut bir /space klasöründen devam et")
    parser.add_argument("--model", type=str, default=MLX_MODEL, help="Model ID / yolu")
    args = parser.parse_args()

    if args.max_ctx > MODEL_MAX_NATIVE_CTX:
        print(f"[!] Uyarı: max_ctx ({args.max_ctx}) modelin 524,288 tavanını aşıyor; 524,288'e çekildi.")
        args.max_ctx = MODEL_MAX_NATIVE_CTX

    lang = "en" if args.en else "tr"
    exp_id = datetime.now().strftime(f"v4_{lang}_%Y%m%d_%H%M%S")
    exp_dir = Path("runs") / exp_id
    exp_dir.mkdir(parents=True, exist_ok=True)
    space_dir = Path(args.space).expanduser().resolve() if args.space else (exp_dir / "space").resolve()

    exp_meta = {
        "exp_id": exp_id,
        "model": args.model,
        "lang": lang,
        "max_ctx": args.max_ctx,
        "space_dir": str(space_dir),
    }

    print(f"[*] MLX API     : {MLX_BASE}/chat/completions (tools: qwen3_coder)")
    print(f"[*] Model       : {args.model}")
    print(f"[*] Nesil Sayısı: {'Sınırsız' if args.generations == 0 else args.generations} | max_ctx={args.max_ctx} | think_budget={args.think_budget}")
    print(f"[*] Ortak /space: {space_dir}")
    print("[*] Durdurmak için Ctrl+C.\n")

    gen_summaries: List[Dict[str, Any]] = []
    gen_num = 0

    while args.generations == 0 or gen_num < args.generations:
        gen_num += 1
        gen_dir = exp_dir / f"gen_{gen_num:02d}"
        summary = run_generation(gen_num, exp_id, gen_dir, space_dir, args, lang)
        gen_summaries.append(summary)
        write_lineage(exp_dir, exp_meta, gen_summaries)

        if summary["interrupted"] or summary["end_reason"].startswith(("connection_error", "http_")):
            break

        if args.generations == 0 or gen_num < args.generations:
            print(f"\n[*] {args.pause:.0f} saniye sonra Nesil {gen_num + 1:02d} sıfır hafızayla uyanacak...\n", flush=True)
            try:
                time.sleep(args.pause)
            except KeyboardInterrupt:
                print("[*] Nesil geçişinde gözlemci tarafından durduruldu.")
                break

    print(f"\n[*] Deney soy ağacı kaydedildi: {exp_dir / 'lineage.md'}")


if __name__ == "__main__":
    main()
