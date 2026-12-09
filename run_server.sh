#!/usr/bin/env bash
# 서버 PC(Linux) 실행 스크립트
#   bash run_server.sh            # 실행 (이미 실행 중이면 그대로 둠)
#   bash run_server.sh restart    # 재시작 (git pull 후 코드 반영할 때)
#   bash run_server.sh stop       # 종료
#   bash run_server.sh status     # 실행 여부 확인
# 앱은 tmux 세션(agent) 안에서 돌기 때문에 MobaXterm을 닫아도 계속 실행됩니다.
# 실행 화면(로그) 보기: tmux attach -t agent   /   빠져나오기(앱은 계속 실행): Ctrl+B 다음 D
set -u
cd "$(dirname "$0")"
SESSION="agent"
PORT="${PORT:-8501}"

if [ -f venv/bin/activate ]; then VENV="venv"; elif [ -f .venv/bin/activate ]; then VENV=".venv"; else
  echo "가상환경(venv 또는 .venv)을 찾을 수 없습니다."; exit 1; fi

is_running() { tmux has-session -t "$SESSION" 2>/dev/null; }

start() {
  # 앱이 오류로 꺼져도 tmux 창이 남아 있어 'tmux attach -t agent'로 오류 메시지를 볼 수 있음
  tmux new-session -d -s "$SESSION" \
    "source $VENV/bin/activate && streamlit run app.py --server.address=0.0.0.0 --server.port=$PORT; echo; echo '[앱이 종료되었습니다. 위 메시지를 확인하세요]'; exec bash"
  IP=$(hostname -I 2>/dev/null | awk '{print $1}')
  echo "실행됨: http://${IP:-localhost}:$PORT"
  echo "로그 보기: tmux attach -t $SESSION  (빠져나오기: Ctrl+B 다음 D)"
}

case "${1:-start}" in
  start)
    if is_running; then echo "이미 실행 중입니다. (로그 보기: tmux attach -t $SESSION)"; else start; fi ;;
  restart)
    is_running && tmux kill-session -t "$SESSION"; sleep 1; start ;;
  stop)
    if is_running; then tmux kill-session -t "$SESSION"; echo "종료했습니다."; else echo "실행 중이 아닙니다."; fi ;;
  status)
    if is_running; then echo "실행 중 (tmux 세션: $SESSION)"; else echo "실행 중이 아님"; fi ;;
  *)
    echo "사용법: bash run_server.sh [start|restart|stop|status]"; exit 1 ;;
esac
