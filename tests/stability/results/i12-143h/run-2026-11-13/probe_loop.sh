#!/bin/sh
# I12 DoD-1: 143h 稳定性挂机（Q8 同款判据）
# 僵尸排除：容器 PID1(sleep) 不收尸，历史 pkill 的 defunct 实例会干扰
# pgrep -x alethd 的首个匹配 —— 采样 PID 必须跳过 Z 状态。
export PYTHONPATH=/app/app
END=$(( $(date +%s) + 514800 ))
SEQ=$(date +%s)
echo "ts,probe,fp_rss_kb,ad_rss_kb" > /work/probes_143h_v2.csv
FP_PID=""
for p in $(pgrep -f "focalplane.server"); do
  [ "$(awk '{print $3}' /proc/$p/stat 2>/dev/null)" = "Z" ] && continue
  grep -q python "/proc/$p/comm" 2>/dev/null || continue
  FP_PID=$p; break
done
AD_PID=""
for p in $(pgrep -x alethd); do
  [ "$(awk '{print $3}' /proc/$p/stat 2>/dev/null)" = "Z" ] && continue
  AD_PID=$p; break
done
echo "sampled_pids fp=$FP_PID ad=$AD_PID" >> /work/probes_143h_v2.csv
while [ $(date +%s) -lt $END ]; do
  SEQ=$((SEQ+1))
  P=ok
  if ! python /app/probe.py --key-hex /work/probe_key.hex --seq $SEQ --idempotent > /work/probe_err.log 2>&1; then
    P=fail
  fi
  FPRSS=""
  ADRSS=""
  [ -n "$FP_PID" ] && FPRSS=$(awk '/VmRSS/ {print $2}' /proc/$FP_PID/status 2>/dev/null)
  [ -n "$AD_PID" ] && ADRSS=$(awk '/VmRSS/ {print $2}' /proc/$AD_PID/status 2>/dev/null)
  echo "$(date -u +%FT%TZ),$P,$FPRSS,$ADRSS" >> /work/probes_143h_v2.csv
  FAILS=$(grep -c ",fail" /work/probes_143h_v2.csv 2>/dev/null || echo 0)
  if [ "$FAILS" -gt 50 ]; then
    echo "ABORT: $FAILS probe failures" >> /work/probes_143h_v2.csv
    break
  fi
  sleep 30
done
echo "DONE" >> /work/probes_143h_v2.csv
