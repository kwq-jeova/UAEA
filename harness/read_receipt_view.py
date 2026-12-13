"""Display-only lookup in a shared Workflow snapshot. Text is never a receipt."""
import re


CAPABILITY = "document.read_section"
# Accept quoted Markdown paths (including spaces) and simple standalone names.
# Do not resolve aliases, strip directories or infer a target from prose.
MENTION = re.compile(r"`([^`\r\n]{1,256}\.md)`|(?<![\w./:\\-])([\w./-]{1,256}\.md)(?![\w/-]|\.\w)",
                     re.IGNORECASE | re.ASCII)


def read_receipt_view(snapshot, *, thread_id, turn_id, input_id, answer, item_id):
    workflow = snapshot.get("workflow_continuity", {})
    if (not all((thread_id, turn_id, input_id, item_id, workflow.get("workflow_id")))
            or snapshot.get("thread_id") != thread_id or snapshot.get("last_turn_id") != turn_id
            or snapshot.get("current_input_id") != input_id
            or snapshot.get("task_id") != workflow["workflow_id"]
            or not any(r["turn_id"] == turn_id for r in workflow.get("turn_receipts", []))):
        return None
    mentions = dict.fromkeys(m[1] or m[2] for text in (answer, snapshot.get("last_user_input", ""))
                             for m in MENTION.finditer(text))
    paths = {}
    latest = {}
    for step in workflow["attempts"]:
        action = step["action"]
        contract = action.get("execution_contract") or {}
        obs = (action.get("host_execution_receipt") or {}).get("execution_observation") or {}
        ids = action.get("harness") or {}
        cid, tid = ids.get("call_id"), ids.get("turn_id")
        if (not cid or not tid or contract.get("action_id") != cid
                or contract.get("workflow_id") != workflow["workflow_id"]
                or contract.get("capability") != CAPABILITY or obs.get("capability") != CAPABILITY
                or not obs.get("observation_id")):
            continue
        params = contract.get("effective_parameters") or {}
        if contract.get("allowed") is False:
            params = contract.get("proposed_parameters") or {}
        path = params.get("path")
        if not isinstance(path, str) or not path:
            continue
        scope = "current" if tid == turn_id else "prior"
        if scope == "current":
            paths.setdefault(path, None)
        latest[path, scope] = dict(turn_id=tid, call_id=cid, observation_id=obs["observation_id"],
                                   section_index=params.get("section_index"), status=obs["status"])
        if obs["status"] != "success":
            latest[path, scope]["detail"] = str(obs.get("message", ""))[:240]
    paths.update(mentions)
    if not paths:
        return None
    return dict(schema="uaea.read_receipt_view.v1", thread_id=thread_id, turn_id=turn_id,
                workflow_id=workflow["workflow_id"], input_id=input_id, answer_item_id=item_id,
                files=[dict(path=path, current=latest.get((path, "current")),
                            prior=latest.get((path, "prior"))) for path in list(paths)[:8]],
                omitted_files=max(0, len(paths)-8))
