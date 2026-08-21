#!/bin/bash
# 360news 수집 래퍼 — cron/launchd 에서 호출
cd "$(dirname "$0")"
mkdir -p logs
/Library/Frameworks/Python.framework/Versions/3.12/bin/python3 collector.py -q >> logs/collect.log 2>&1
echo "$(date '+%F %T') exit=$?" >> logs/collect.log
