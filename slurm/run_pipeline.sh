#!/bin/bash
#!/bin/bash

TIMESTAMP=$(date +"%Y%m%d_%H%M%S")

LOG_DIR="logs/log_${TIMESTAMP}"

mkdir -p "$LOG_DIR"

python code/pipeline.py --start-year 2020 --end-year 2020
echo "Logs saved in ${LOG_DIR}"

