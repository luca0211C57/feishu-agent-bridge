"""python -m agent_bridge.doctor : validate config.json / apps.json and check every backend is usable. No network calls."""
import json, os, sys

from . import settings as S


def main():
    bad = 0
    print(f"data dir:  {S.DATA}\nworkspace: {S.WORKDIR}")
    try:
        c = S.conf()
        S.load_agents(c)
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as e:
        print("config: FAIL -", e); sys.exit(1)
    if not S.AGENTS:
        print(f"config: FAIL - no agents in {S.CONF_PATH}"); sys.exit(1)
    for n, a in S.AGENTS.items():
        ok, msg = a.backend.available()
        bad += (not ok)
        print(f"  {'ok  ' if ok else 'FAIL'} {n:<12} backend={a.backend_name:<17} kind={a.kind:<8} {msg}")
    try:
        with open(S.APPS_PATH, encoding="utf-8") as f:
            apps = json.load(f)
        for k, v in apps.items():
            have = bool(v.get("app_id") or os.environ.get(v.get("app_id_env") or "")) and \
                   bool(v.get("app_secret") or os.environ.get(v.get("app_secret_env") or ""))
            good = have and v.get("agent") in S.AGENTS
            bad += (not good)
            print(f"  {'ok  ' if good else 'FAIL'} app {k:<10} -> agent {v.get('agent')!r}" + ("" if good else "  (missing credentials or unknown agent)"))
    except FileNotFoundError:
        print(f"apps: {S.APPS_PATH} not found (fine for --dry-run; required for the real bridge)")
    print("RESULT:", "all good" if not bad else f"{bad} problem(s)")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
