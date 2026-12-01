import sys, json
rs = [json.loads(l) for l in sys.stdin if l.strip()]
for r in rs:
    u = r["usage"] or {}
    print(f"  req msgs={r['n_msgs']:>2} tools={r['n_tools']:>2} bytes={r['req_bytes']:>6} "
          f"prompt_tok={u.get('prompt_tokens')} out_tok={u.get('completion_tokens')} "
          f"max_tokens={r['max_tokens']} status={r['status']}{' REJECTED' if r.get('rejected') else ''}")
mx = max([(r["usage"] or {}).get("prompt_tokens", 0) for r in rs] or [0])
ok=[(r["usage"] or {}).get("prompt_tokens",0) for r in rs if not r.get("rejected")]
print(f"  requests={len(rs)} rejected={sum(1 for r in rs if r.get('rejected'))} max_prompt_tok_sent={mx} max_prompt_tok_accepted={max(ok or [0])}")
