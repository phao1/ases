#!/usr/bin/env bash
# usage: run_probe.sh opencode|pi <window>
set -u
AGENT=$1; WIN=${2:-20000}; OUT=$((WIN/5)); [ $OUT -gt 4096 ] && OUT=4096
D=$PWD/w_${AGENT}_${WIN}; rm -rf "$D"; mkdir -p "$D/work" "$D/home/pi"; cp ${REPO:-repo_small}/* "$D/work/"; cp window-guard.ts "$D/home/"; chmod -R 777 "$D"
PROMPT=${P:-'Fix the bug in calc.py so that `python3 test_calc.py` prints ALL TESTS PASSED. Run the test to verify. Be brief.'}
MARK=$(wc -l < meter.jsonl)
if [ "$AGENT" = opencode ]; then
  CFG=$(printf '{"providers":{"sca":{"name":"probe","env":["SCA_MODEL_KEY"],"package":"@opencode/ai/providers/openai-compatible","settings":{"baseURL":"http://127.0.0.1:18080/v1"},"models":{"deepseek-flash":{"limit":{"context":%d,"output":%d}}}}},"permission":{"websearch":"deny","webfetch":"deny"}}' $WIN $OUT)
  CID=$(docker run -d --network host -v "$D/work:/work" -v "$D/home:/agent" -w /work -e HOME=/agent -e SCA_MODEL_KEY=dummy -e OPENCODE_CONFIG_CONTENT="$CFG" -v $HOME/projects/SuperCLoudAgent/.data/opencode/bin/2.3.0-sca.10/opencode:/opt/opencode/opencode:ro --entrypoint /opt/opencode/opencode sca-sandbox-opencode:latest run --standalone --auto --archived --format json -m sca/deepseek-flash -- "$PROMPT")
else
  printf '{"compaction":{"enabled":true,"reserveTokens":%d,"keepRecentTokens":%d}}' ${PI_RESERVE:-16384} ${PI_KEEP:-20000} > "$D/home/pi/settings.json"
  printf '{"providers":{"sca":{"baseUrl":"http://127.0.0.1:18080/v1","api":"openai-completions","apiKey":"$SCA_MODEL_KEY","models":[{"id":"deepseek-flash","contextWindow":%d,"maxTokens":%d}]}}}' $WIN $OUT > "$D/home/pi/models.json"
  CID=$(docker run -d --network host -v "$D/work:/work" -v "$D/home:/agent" -w /work -e HOME=/agent -e PI_CODING_AGENT_DIR=/agent/pi -e PI_OFFLINE=1 -e PI_TELEMETRY=0 -e SCA_MODEL_KEY=dummy -e PROMPT="$PROMPT" -e PI_EXT=${PI_EXT:-} -e PI_GUARD_MAX_CALLS=${PI_GUARD_MAX_CALLS:-1} -e PI_GUARD_RESULT_CHARS=${PI_GUARD_RESULT_CHARS:-9000} --entrypoint sh sca-sandbox-pi:latest -c 'printf "%s" "$PROMPT" | pi ${PI_EXT:+--no-extensions -e /agent/window-guard.ts} --print --mode json --offline --no-approve --no-skills --no-prompt-templates --no-themes --no-mcp --provider sca --model deepseek-flash')
  # pi reads the prompt from stdin; feed it explicitly
fi
CG=/sys/fs/cgroup/system.slice/docker-$CID.scope/memory.peak; PEAK=0; T0=$(date +%s)
while [ "$(docker inspect -f '{{.State.Running}}' $CID 2>/dev/null)" = true ]; do
  v=$(cat $CG 2>/dev/null || echo 0); [ "$v" -gt "$PEAK" ] && PEAK=$v
  [ $(( $(date +%s) - T0 )) -gt 240 ] && { docker kill $CID >/dev/null; echo TIMEOUT; }
  sleep 0.5
done
EXIT=$(docker inspect -f '{{.State.ExitCode}}' $CID); docker logs $CID > "$D/agent.log" 2>&1; docker rm $CID >/dev/null
echo "agent=$AGENT window=$WIN exit=$EXIT secs=$(( $(date +%s) - T0 )) peak_mem_MB=$((PEAK/1048576))"
[ -f "$D/work/test_calc.py" ] && echo "test: $(cd "$D/work" && python3 test_calc.py 2>&1 | tail -1)"; echo "final: $(grep -o "SUM=[0-9]*" "$D/agent.log" | tail -1)"
tail -n +$((MARK+1)) meter.jsonl | python3 summarize.py
