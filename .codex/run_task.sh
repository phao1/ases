#!/usr/bin/env bash
# usage: run_task.sh <NN> <spec.md>   — runs Codex in worktree ../ases-wt/<NN>
set -u
NN=$1; SPEC=$2; ROOT=/home/ubuntu/projects/ases; WT=/home/ubuntu/projects/ases-wt/$NN
{ echo "You are a senior Python engineer working in the git worktree at $WT (branch codex/$NN) of the ASES project."
  echo "Use the Python interpreter /home/ubuntu/projects/ases/.venv/bin/python (pytest is installed there): run tests with"
  echo "  /home/ubuntu/projects/ases/.venv/bin/python -m pytest"
  echo "from the worktree root. Follow AGENTS.md. Implement the task spec below completely, iterate until all tests pass, do not commit."
  echo; cat "$SPEC"; } > $ROOT/.codex/out/$NN.prompt.md
MODEL=${CODEX_MODEL:-gpt-6.3-astra}; EFFORT=${CODEX_EFFORT:-high}
codex exec -C "$WT" -m "$MODEL" -c model_reasoning_effort="$EFFORT" --sandbox workspace-write \
  -o $ROOT/.codex/out/$NN.last.md - < $ROOT/.codex/out/$NN.prompt.md > $ROOT/.codex/out/$NN.log 2>&1
echo "codex $NN exit=$?"
