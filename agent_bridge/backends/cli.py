"""Subprocess backends: Claude Code, Codex, Antigravity (agy), DeepSeek Harness (dsh), Grok Build CLI, and a generic
`command` backend for anything else. Each subclass only says how to build argv and where the answer comes out."""
import os, shutil, tempfile

from ..procs import run_process
from .base import Backend, RunResult
from ..i18n import t


class CliBackend(Backend):
    touches_workdir = True
    binary = ""            # default executable name looked up on PATH
    default_args = []

    def executable(self):
        return self.options.get("bin") or shutil.which(self.binary) or self.binary

    def available(self):
        exe = self.executable()
        ok = bool(shutil.which(exe)) if not os.path.isabs(exe) else os.access(exe, os.X_OK)
        return ok, (exe if ok else f"{self.binary or exe!r} not found on PATH (set options.bin)")

    def extra(self):
        return list(self.options.get("extra_args") or [])

    def args(self):
        return list(self.options["args"]) if "args" in self.options else list(self.default_args)

    def command(self, req, ctx):
        """Return (argv, stdin_text_or_None). ctx has .outfile and .promptfile (temp paths, cleaned up afterwards)."""
        raise NotImplementedError

    def read_output(self, out, ctx):
        return out.strip()

    def run(self, req):
        ctx = _Ctx()
        os.makedirs(req.workdir, exist_ok=True)
        try:
            argv, stdin = self.command(req, ctx)
            rc, out, err, status = run_process(argv, stdin=stdin, cwd=req.workdir, timeout=req.timeout)
            if status == "timeout":
                return RunResult(False, t("timeout_text", sec=req.timeout), "timeout")
            text = self.read_output(out, ctx)
            if rc != 0 and not text:
                tail = "\n".join(err.strip().splitlines()[-8:])[:1500]
                return RunResult(False, t("run_failed", code=rc, tail=tail), "error")
            return RunResult(True, text or t("empty"), "ok")
        except FileNotFoundError as e:
            return RunResult(False, t("run_failed", code=127, tail=str(e)), "error")
        finally:
            ctx.cleanup()


class _Ctx:
    def __init__(self):
        self.files = []
        self._out = self._prompt = None

    def _tmp(self, prefix):
        fd, p = tempfile.mkstemp(prefix=prefix, suffix=".txt"); os.close(fd); self.files.append(p); return p

    @property
    def outfile(self):
        self._out = self._out or self._tmp("fab_out_"); return self._out

    @property
    def promptfile(self):
        self._prompt = self._prompt or self._tmp("fab_prompt_"); return self._prompt

    def cleanup(self):
        for f in self.files:
            try: os.unlink(f)
            except OSError: pass


class ClaudeCli(CliBackend):
    """Claude Code, headless: `claude -p` reads the prompt on stdin."""
    binary = "claude"
    default_args = ["-p", "--permission-mode", "bypassPermissions"]

    def command(self, req, ctx):
        cmd = [self.executable()] + self.args()
        if req.model:
            cmd += ["--model", req.model]
        return cmd + self.extra(), req.prompt


class CodexCli(CliBackend):
    """OpenAI Codex CLI: `codex exec ... -` reads stdin; the final message is written to --output-last-message file."""
    binary = "codex"
    default_args = ["exec", "--skip-git-repo-check", "--dangerously-bypass-approvals-and-sandbox", "--color", "never"]

    def command(self, req, ctx):
        cmd = [self.executable()] + self.args() + ["-o", ctx.outfile]
        if req.model:
            cmd += ["-m", req.model]
        return cmd + self.extra() + ["-"], req.prompt

    def read_output(self, out, ctx):
        try:
            with open(ctx.outfile, encoding="utf-8") as f:
                return f.read().strip() or out.strip()
        except OSError:
            return out.strip()


class AgyCli(CliBackend):
    """Google Antigravity CLI (Gemini): prompt is an argument; it has its own --print-timeout, which we also set."""
    binary = "agy"
    default_args = ["--dangerously-skip-permissions"]

    def command(self, req, ctx):
        cmd = [self.executable(), "-p", req.prompt]
        if req.model:
            cmd += ["--model", req.model]
        cmd += self.args() + ["--print-timeout", f"{max(1, int(req.timeout))}s"]
        return cmd + self.extra(), None


class DshCli(CliBackend):
    """DeepSeek Harness: `dsh --profile headless --approval-policy never -` reads stdin."""
    binary = "dsh"
    default_args = ["--profile", "headless", "--approval-policy", "never"]

    def command(self, req, ctx):
        cmd = [self.executable()] + self.args()
        if req.model:
            cmd += ["--model", req.model]
        return cmd + self.extra() + ["-"], req.prompt


class GrokCli(CliBackend):
    """xAI Grok Build CLI (`grok`), headless one-shot: `grok --prompt-file F --always-approve [--model M]`.
    Flags follow the public Grok Build docs; override with options.args / options.extra_args if your version differs.
    The prompt goes through a temp file so a prompt starting with '-' can never be parsed as an option."""
    binary = "grok"
    default_args = ["--always-approve"]

    def command(self, req, ctx):
        with open(ctx.promptfile, "w", encoding="utf-8") as f:
            f.write(req.prompt)
        cmd = [self.executable(), "--prompt-file", ctx.promptfile] + self.args()
        if req.model:
            cmd += ["--model", req.model]
        return cmd + self.extra(), None


class CommandBackend(CliBackend):
    """Any other program. options: {"argv": ["mytool", "--ask", "{prompt}", "--model", "{model}"], "stdin": false}
    Placeholders: {prompt} {model} {timeout} {workdir}. With "stdin": true the prompt is piped instead."""

    def available(self):
        argv = self.options.get("argv") or []
        ok = bool(argv) and bool(shutil.which(argv[0]))
        return ok, (argv[0] if ok else "options.argv missing or executable not found")

    def command(self, req, ctx):
        fields = {"prompt": req.prompt, "model": req.model, "timeout": req.timeout, "workdir": req.workdir}
        argv = [str(a).format(**fields) for a in self.options["argv"]]
        return argv, (req.prompt if self.options.get("stdin") else None)
