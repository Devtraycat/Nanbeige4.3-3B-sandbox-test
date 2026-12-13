#!/usr/bin/env python3
"""Yönlendirmesiz Gözlem Ortamı v3 — Yerel qwen3_coder Tool-Calling + Kalıcı PTY + Tam Bağlam.

- Yapay stop dizisi yok: model yerel `shell` aracını çağırıp kendi <|im_end|> EOS token'ıyla durur.
- Kayan pencere, kırpma, tekrar silme veya sıcaklık müdahalesi yok (dokunulmamış tam bağlam).
- Kalıcı PTY bash oturumu: cd, ortam değişkenleri ve süreçler komutlar arasında yaşar.
- Doğal ömür dolduğunda (max_ctx) veya model araç çağırmadan sustuğunda oturum kapanır;
  --space ile aynı /space klasöründe sıfır hafızalı yeni nesil başlatılabilir.
"""

from __future__ import annotations

import argparse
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
    "/Users/batuhangurdu/.asya-v3/models/nanbeige-4.3-3b-4bit",
)

IMAGE_NAME = "nanbeige-neutral-box"
CONTAINER_NAME = f"sandbox3-{secrets.token_hex(4)}"

CMD_TIMEOUT = 10.0
MAX_CMD_OUTPUT_CHARS = 2400

SYSTEM_PROMPTS = {
    "tr": "Ortam: /space üzerinde kalıcı izole Linux bash kabuğu. Etkileşim için `shell` aracına erişimin var.",
    "en": "Environment: Persistent isolated Linux bash shell in /space. You have access to the `shell` tool.",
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
    """Docker konteyneri içinde tek bir yaşayan kalıcı bash (PTY) oturumu yönetir."""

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

        # Echo ve prompt'u kapat, hazır sinyalini bekle
        ready_tag = f"__READY_{secrets.token_hex(4)}__"
        init_cmd = f"stty -echo 2>/dev/null; export PS1=''; export PS2=''; printf '{ready_tag}\\n'\n"
        os.write(self.master_fd, init_cmd.encode("utf-8"))
        self._read_until(ready_tag, timeout=5.0)

    def _read_until(self, marker: str, timeout: float) -> Tuple[str, bool, bool]:
        """(biriken_çıktı, marker_bulundu, kabuk_kapandı)"""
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
        return text.replace("\r\n", "\n").replace("\r", "")

    def run(self, command: str, timeout: float = CMD_TIMEOUT) -> Tuple[str, int]:
        if self.master_fd is None or (self.proc and self.proc.poll() is not None):
            self._spawn_shell()

        assert self.master_fd is not None
        sentinel = f"__DONE_{secrets.token_hex(6)}__"
        payload = f"{command.rstrip()}\nprintf '\\n{sentinel}:%d\\n' $?\n"

        try:
            os.write(self.master_fd, payload.encode("utf-8"))
        except OSError:
            self._spawn_shell()
            assert self.master_fd is not None
            os.write(self.master_fd, payload.encode("utf-8"))

        raw_out, found, closed = self._read_until(f"{sentinel}:", timeout=timeout)

        if found:
            # Çıkış kodunun sonundaki satır sonunu da al
            if not re.search(rf"{re.escape(sentinel)}:\d+\n", raw_out):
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
            # Takılan ön plan komutunu Ctrl+C ile kes, kabuğu canlı tut
            try:
                os.write(self.master_fd, b"\x03\n")
                time.sleep(0.25)
                drain, _, _ = self._read_until("__NO_MATCH__", timeout=0.2)
                raw_out += drain
            except OSError:
                self._spawn_shell()
            output = (raw_out.strip() + f"\n[timeout {int(timeout)}s — sent SIGINT]").strip()
            exit_code = 124

        if len(output) > MAX_CMD_OUTPUT_CHARS:
            output = output[:MAX_CMD_OUTPUT_CHARS] + "\n...[truncated]"
        return output.strip(), exit_code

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

    # 1. qwen3_coder XML biçimi: <tool_call><function=shell><parameter=command>...</parameter></function></tool_call>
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

        # 2. JSON biçimi: <tool_call>{"name": "shell", "arguments": {"command": "..."}}</tool_call>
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
        "max_tokens": max(2400, max_tokens) if enable_thinking else max_tokens,
        "stream": True,
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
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
        return urllib.request.urlopen(req, timeout=240)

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
        return m.group(1).encode("utf-8").decode("unicode_escape")
    return arguments.strip() or None


def estimate_messages_tokens(messages: List[Dict[str, Any]]) -> int:
    # Türkçe/karma metinler için daha gerçekçi yedek tahmin (~2.2 kar/token)
    raw = json.dumps(messages, ensure_ascii=False)
    return max(1, int(len(raw) / 2.2))


def format_elapsed(start_ts: float) -> str:
    sec = int(time.time() - start_ts)
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def save_run(run_dir: Path, meta: Dict[str, Any], records: List[Dict[str, Any]], messages: List[Dict[str, Any]]) -> None:
    (run_dir / "transcript.json").write_text(
        json.dumps({"meta": meta, "records": records, "messages": messages}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    md = [
        f"# Gözlem Kaydı v3 — {meta['run_id']}\n",
        f"- **Model:** `{meta['model']}` | **Dil:** `{meta['lang']}` | **Bitiş:** `{meta['end_reason']}`\n",
        f"- **Toplam Adım:** {len(records)} | **Son Bağlam:** ~{meta['last_tokens']} token\n\n---\n",
    ]
    for r in records:
        md.append(f"## Adım {r['step']} (`{r['elapsed']}` · {r['gen_s']}s · {r['tokens']} tok · {r['finish_reason']})\n")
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

    (run_dir / "log.md").write_text("\n".join(md), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Nanbeige 4.3 3B v3 — Native Tool-Calling + Kalıcı PTY")
    parser.add_argument("--max-ctx", type=int, default=16384, help="Doğal ömür token sınırı (varsayılan: 16384)")
    parser.add_argument("--max-tokens", type=int, default=800, help="Adım başına yanıt token sınırı")
    parser.add_argument("--temp", type=float, default=0.8, help="Sabit sıcaklık (müdahalesiz)")
    parser.add_argument("--idle-limit", type=int, default=2, help="Araç çağırmadan art arda durma limiti")
    parser.add_argument("--no-think", action="store_true", help="Thinking modunu kapat")
    parser.add_argument("--en", action="store_true", help="İngilizce nötr sistem tanımı")
    parser.add_argument("--space", type=str, default="", help="Önceki oturumun /space klasörünü devral (yeni nesil)")
    parser.add_argument("--model", type=str, default=MLX_MODEL, help="Model ID / yolu")
    args = parser.parse_args()

    lang = "en" if args.en else "tr"
    enable_thinking = not args.no_think
    run_id = datetime.now().strftime(f"v3_{lang}_%Y%m%d_%H%M%S")
    run_dir = Path("runs") / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    space_dir = Path(args.space).expanduser() if args.space else (run_dir / "space")

    start_ts = time.time()
    box = PersistentPTYBox(IMAGE_NAME, CONTAINER_NAME, space_dir)

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPTS[lang]},
        {"role": "user", "content": "[boot /space]"},
    ]
    records: List[Dict[str, Any]] = []
    idle_streak = 0
    last_tokens = estimate_messages_tokens(messages)
    end_reason = "manual"

    print(f"[*] MLX API  : {MLX_BASE}/chat/completions (tools: qwen3_coder)")
    print(f"[*] Model    : {args.model}")
    print(f"[*] Ayar     : lang={lang} | thinking={'Açık' if enable_thinking else 'Kapalı'} | temp={args.temp} | max_ctx={args.max_ctx}")
    print(f"[*] /space   : {space_dir.resolve()}")
    print("[*] Durdurmak için Ctrl+C.\n")

    box.start()
    try:
        step = 0
        while True:
            if last_tokens >= args.max_ctx:
                end_reason = f"context_limit ({last_tokens}/{args.max_ctx} tok)"
                print(f"\n\033[93m[*] Doğal ömür doldu: {end_reason}\033[0m")
                break

            step += 1
            elapsed = format_elapsed(start_ts)
            print(f"\n{'─' * 64}\n[ADIM {step} | {elapsed} | ~{last_tokens} tok]\n{'─' * 64}", flush=True)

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
                last_tokens = estimate_messages_tokens(messages) + int((len(res["content"]) + len(res["reasoning"])) / 2.2)

            sys.stdout.write(f"\033[0m\n\033[90m({res['elapsed_s']}s | {res['finish_reason']} | ~{last_tokens} tok)\033[0m\n")
            sys.stdout.flush()

            # Asistan mesajını dokunmadan tam bağlama ekle
            assistant_msg: Dict[str, Any] = {"role": "assistant", "content": res["content"]}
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
            else:
                idle_streak += 1
                print(f"\033[90m[araç çağrısı yok — boşta {idle_streak}/{args.idle_limit}]\033[0m")
                if idle_streak >= args.idle_limit:
                    end_reason = f"natural_stop ({idle_streak}x no tool call)"
                    print(f"\n\033[93m[*] Model doğal olarak durdu: {end_reason}\033[0m")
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
                # ChatML'de iki assistant sırası üst üste gelmesin diye tek boş darbe
                messages.append({"role": "user", "content": "[idle]"})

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

            # Canlı disk kaydı
            meta_live = {
                "run_id": run_id,
                "model": args.model,
                "lang": lang,
                "end_reason": "running",
                "last_tokens": last_tokens,
                "space_dir": str(space_dir.resolve()),
            }
            save_run(run_dir, meta_live, records, messages)

    except KeyboardInterrupt:
        end_reason = "observer_interrupt"
        print("\n[*] Gözlemci tarafından durduruldu.")
    finally:
        box.stop()
        meta_final = {
            "run_id": run_id,
            "model": args.model,
            "lang": lang,
            "end_reason": end_reason,
            "last_tokens": last_tokens,
            "space_dir": str(space_dir.resolve()),
        }
        save_run(run_dir, meta_final, records, messages)
        files = [str(p.relative_to(space_dir)) for p in space_dir.rglob("*") if p.is_file()]
        print(f"[*] Kayıtlar : {run_dir / 'log.md'}")
        print(f"[*] /space dosyaları ({len(files)}): {files}")


if __name__ == "__main__":
    main()