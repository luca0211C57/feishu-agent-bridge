"""Prompt assembly. Returns (system, user): the instruction block and the conversation block. CLIs get both joined;
API backends send them as separate messages."""
from . import settings as S
from .i18n import t


def build_prompt_parts(agent, channel_label, history, trigger_text, user_name, is_manager, is_dm, broadcast=False,
                       is_deputy=False, takeover=False, manager="", deputy="", deputy_timeout_min=2,
                       extra_triggers=None, light=False):
    a = S.AGENTS[agent]
    others = ", ".join(f"@{n}" for n in S.AGENTS if n != agent)
    team = "; ".join(f"{n}={v.short_role}" for n, v in S.AGENTS.items())
    sysl = [t("intro", agent=agent, role=a.role or "general assistant"),
            t("team", team=team, user=user_name),
            t("workspace", workdir=S.WORKDIR),
            t("channel_dm", label=channel_label) if is_dm else t("channel_group", label=channel_label, others=others)]
    if not is_dm and manager:
        sysl.append(t("manager_info", manager=manager, deputy_part=t("deputy_name", deputy=deputy) if deputy else ""))
    if is_deputy and not is_dm and not takeover and manager:
        sysl.append(t("deputy_info", manager=manager, minutes=deputy_timeout_min))
    if takeover:
        sysl.append(t("takeover", manager=manager, minutes=deputy_timeout_min))
    if is_manager and not is_dm:
        sysl.append(t("manager_group"))
    if light or broadcast:
        sysl.append(t("light"))
    if broadcast:
        tail = (t("broadcast_manager") if is_manager else
                t("broadcast_deputy", manager=manager) if is_deputy else
                t("broadcast_member", manager=manager, deputy=deputy) if (manager and deputy) else
                t("broadcast_member_nodep", manager=manager or "the manager"))
        sysl.append(t("broadcast") + (" " if t("broadcast")[-1] != " " else "") + tail.strip())
    if extra_triggers:
        sysl.append(t("extra")); sysl.extend(extra_triggers)
    sysl.append(t("format"))
    userl = [t("history_head")]
    for m in history:
        txt = m["text"]
        if len(txt) > 2000:
            txt = txt[:2000] + t("truncated")
        userl.append(f"[{m['sender']}] {txt}")
    userl.append(t("history_tail"))
    userl.append(t("trigger", text=trigger_text))
    return "\n".join(sysl), "\n".join(userl)


def build_prompt(*args, **kw):
    s, u = build_prompt_parts(*args, **kw)
    return s + "\n" + u
