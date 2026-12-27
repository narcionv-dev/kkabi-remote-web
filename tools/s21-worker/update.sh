#!/usr/bin/env bash
# update.sh — s21-worker 1회 업데이트 스크립트 (Termux · git · python3 만 사용)
#
# 사용:
#   bash tools/s21-worker/update.sh [--repo-dir DIR] [--worker-dir DIR]
#                                  [--branch main] [--remote origin] [--no-restart]
#
# 순서:
#   1) git fetch <remote> <branch> → git pull --ff-only <remote> <branch>
#      (dirty worktree · 다른 브랜치 · ff 불가면 중단)
#   2) 저장소의 tools/s21-worker 추적 파일을 워커 실행 폴더로 복사
#      (.env · config.json · state.json · commands.json · remote-config.json · *.log 는
#       절대 쓰거나 지우지 않는다)
#   3) python3 -m unittest discover -s <worker-dir> — 실패 시
#      git reset --hard <prev_head> + 복사한 파일 원복, 재시작하지 않음
#   4) 통과 시 실행 중인 worker.py 프로세스(PID 확인)를 SIGTERM 으로 내리고
#      새 worker.py 1개를 nohup 으로 기동 (다음 업데이트부터는 텔레그램 /update 로 끝)
#
# 이 스크립트는 임의 셸 문자열을 실행하지 않는다 (인자는 argv 로만 전달).

set -euo pipefail

BRANCH="main"
REMOTE="origin"
REPO_DIR=""
WORKER_DIR=""
RESTART=1
TEST_TIMEOUT=120
KILL_WAIT_SECONDS=30

usage() { sed -n '2,17p' "$0" | sed 's/^# \{0,1\}//'; }
die() { echo "❌ $*" >&2; exit 1; }

# self_update.py 의 _REF_RE 와 같은 수준의 git ref 검증.
# '-' 로 시작하는 값을 git 옵션으로 삼키지 못하게 막는다(인자 주입 방지).
is_valid_ref() {
  local value="$1"
  case "$value" in
    -*) return 1 ;;
  esac
  [[ "$value" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$ ]] || return 1
  case "$value" in
    *..*|*/|*//*) return 1 ;;
  esac
  return 0
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo-dir) [ "$#" -ge 2 ] || die "--repo-dir 값이 필요해요"; REPO_DIR="$2"; shift 2 ;;
    --worker-dir) [ "$#" -ge 2 ] || die "--worker-dir 값이 필요해요"; WORKER_DIR="$2"; shift 2 ;;
    --branch)
      [ "$#" -ge 2 ] || die "--branch 값이 필요해요"
      is_valid_ref "$2" || die "잘못된 --branch 값: $2 (영문·숫자로 시작하는 64자 이내 ref 만 허용)"
      BRANCH="$2"; shift 2 ;;
    --remote)
      [ "$#" -ge 2 ] || die "--remote 값이 필요해요"
      is_valid_ref "$2" || die "잘못된 --remote 값: $2 (영문·숫자로 시작하는 64자 이내 ref 만 허용)"
      REMOTE="$2"; shift 2 ;;
    --no-restart) RESTART=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) die "알 수 없는 인자: $1 (도움말: --help)" ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd -P)"
command -v git >/dev/null 2>&1 || die "git 이 없어요 (Termux: pkg install -y git)"
command -v python3 >/dev/null 2>&1 || die "python3 가 없어요 (Termux: pkg install -y python)"

if [ -z "$REPO_DIR" ]; then
  REPO_DIR="$(git -C "$SCRIPT_DIR" rev-parse --show-toplevel 2>/dev/null || true)"
fi
if [ -z "$REPO_DIR" ] && [ -d "$HOME/repos/kkabi-remote-web/.git" ]; then
  REPO_DIR="$HOME/repos/kkabi-remote-web"
fi
[ -n "$REPO_DIR" ] && [ -d "$REPO_DIR/.git" ] || die "git 저장소를 찾지 못했어요 — --repo-dir <경로> 로 지정해 주세요"
REPO_DIR="$(cd "$REPO_DIR" && pwd -P)"

if [ -z "$WORKER_DIR" ]; then
  if [ -f "$HOME/s21-worker/worker.py" ] && [ -f "$HOME/s21-worker/config.json" ]; then
    WORKER_DIR="$HOME/s21-worker"
  elif [ -f "$SCRIPT_DIR/worker.py" ] && [ -f "$SCRIPT_DIR/config.json" ]; then
    WORKER_DIR="$SCRIPT_DIR"
  else
    WORKER_DIR="$REPO_DIR/tools/s21-worker"
  fi
fi
[ -d "$WORKER_DIR" ] || die "워커 폴더가 없어요: $WORKER_DIR"
WORKER_DIR="$(cd "$WORKER_DIR" && pwd -P)"
SRC_DIR="$(cd "$REPO_DIR/tools/s21-worker" && pwd -P)"

echo "📦 저장소: $REPO_DIR"
echo "📂 워커  : $WORKER_DIR"

# --- 1) dirty worktree / 브랜치 확인 → fetch → ff-only pull -----------------
DIRTY="$(git -C "$REPO_DIR" status --porcelain)"
if [ -n "$DIRTY" ]; then
  printf '%s\n' "$DIRTY" | head -n 10 >&2
  die "작업 트리가 깨끗하지 않아 중단해요 (dirty) — git status 확인 후 다시 실행해 주세요"
fi
CUR_BRANCH="$(git -C "$REPO_DIR" symbolic-ref --short HEAD 2>/dev/null || true)"
[ "$CUR_BRANCH" = "$BRANCH" ] || die "현재 브랜치(${CUR_BRANCH:-?})가 $BRANCH 가 아니라 중단해요"

PREV_HEAD="$(git -C "$REPO_DIR" rev-parse HEAD)"
echo "⬇️  git fetch $REMOTE $BRANCH …"
git -C "$REPO_DIR" fetch --prune "$REMOTE" "$BRANCH" || die "git fetch 실패"
git -C "$REPO_DIR" pull --ff-only "$REMOTE" "$BRANCH" || die "ff-only pull 실패 — 로컬 변경/분기 확인이 필요해요"
NEW_HEAD="$(git -C "$REPO_DIR" rev-parse HEAD)"
echo "🔀 HEAD: ${PREV_HEAD:0:7} → ${NEW_HEAD:0:7}"

# --- 2) 코드 복사 (보호 파일 제외) ------------------------------------------
is_protected() {
  local rel="$1" name="${1##*/}"
  case "$name" in
    .env|config.json|state.json|state.json.corrupt|commands.json|auto_update_state.json|worker.log|worker.pid|worker.lock|remote-config.json) return 0 ;;
    worker.log.*) return 0 ;;
    .env.*) if [ "$name" = ".env.example" ]; then return 1; else return 0; fi ;;
    *.log|*.pyc) return 0 ;;
  esac
  case "/$rel" in */__pycache__/*) return 0 ;; esac
  return 1
}

sync_code() {
  local count=0 f rel src_path dst
  if [ "$SRC_DIR" = "$WORKER_DIR" ]; then echo "$count"; return 0; fi
  while IFS= read -r -d '' f; do
    rel="${f#tools/s21-worker/}"
    if is_protected "$rel"; then continue; fi
    src_path="$REPO_DIR/$f"
    if [ -L "$src_path" ]; then continue; fi
    if [ ! -f "$src_path" ]; then continue; fi
    dst="$WORKER_DIR/$rel"
    if [ -L "$dst" ]; then
      echo "❌ 심볼릭 링크 대상은 덮어쓰지 않아요: $rel" >&2
      return 1
    fi
    mkdir -p "$WORKER_DIR/$(dirname "$rel")" || return 1
    cp -f "$src_path" "$dst" || { echo "❌ 복사 실패: $rel" >&2; return 1; }
    count=$((count + 1))
  done < <(git -C "$REPO_DIR" ls-files -z -- tools/s21-worker)
  echo "$count"
}

rollback() {
  echo "↩️  롤백: git reset --hard ${PREV_HEAD:0:7} + 워커 파일 원복"
  git -C "$REPO_DIR" reset --hard "$PREV_HEAD" >/dev/null 2>&1 || echo "⚠️  git reset --hard 실패 — 수동 확인 필요" >&2
  if [ "$SRC_DIR" != "$WORKER_DIR" ] && [ -s "${ADDED_LIST:-}" ]; then
    while IFS= read -r f; do
      if [ -z "$f" ]; then continue; fi
      rel="${f#tools/s21-worker/}"
      if is_protected "$rel"; then continue; fi
      rm -f "$WORKER_DIR/$rel"
    done < "$ADDED_LIST"
  fi
  sync_code >/dev/null || echo "⚠️  워커 파일 복원 실패 — 수동 확인 필요" >&2
}

ADDED_LIST="$(mktemp "${TMPDIR:-/tmp}/s21-update-added.XXXXXX")"
comm -13 \
  <(git -C "$REPO_DIR" ls-tree -r --name-only "$PREV_HEAD" -- tools/s21-worker | sort) \
  <(git -C "$REPO_DIR" ls-tree -r --name-only "$NEW_HEAD" -- tools/s21-worker | sort) > "$ADDED_LIST" || true

if ! SYNC_COUNT="$(sync_code)"; then
  rollback
  rm -f "$ADDED_LIST"
  die "워커 코드 복사 실패 — 롤백했고 재시작하지 않았어요"
fi
if [ "$NEW_HEAD" = "$PREV_HEAD" ] && [ "$SYNC_COUNT" = "0" ]; then
  rm -f "$ADDED_LIST"
  echo "✅ 이미 최신이에요 (${PREV_HEAD:0:7}) — 재시작할 필요 없음"
  exit 0
fi
echo "📄 코드 복사: ${SYNC_COUNT}개 파일"

# --- 3) unittest 검증 → 실패 시 롤백 ----------------------------------------
TEST_LOG="$(mktemp "${TMPDIR:-/tmp}/s21-update-test.XXXXXX")"
echo "🧪 unittest: python3 -m unittest discover -s $WORKER_DIR (최대 ${TEST_TIMEOUT}s)"
set +e
if command -v timeout >/dev/null 2>&1; then
  ( cd "$WORKER_DIR" && timeout "$TEST_TIMEOUT" python3 -m unittest discover -s "$WORKER_DIR" ) > "$TEST_LOG" 2>&1
else
  ( cd "$WORKER_DIR" && python3 -m unittest discover -s "$WORKER_DIR" ) > "$TEST_LOG" 2>&1
fi
TEST_RC=$?
set -e
if [ "$TEST_RC" -ne 0 ]; then
  echo "❌ 테스트 실패 (exit $TEST_RC) — 마지막 30줄:" >&2
  tail -n 30 "$TEST_LOG" >&2 || true
  rollback
  rm -f "$TEST_LOG" "$ADDED_LIST"
  die "테스트 실패 — 롤백했고 재시작하지 않았어요"
fi
RAN="$(grep -Eo 'Ran [0-9]+ tests?' "$TEST_LOG" | tail -n 1 || true)"
echo "✅ ${RAN:-테스트 통과} — OK"
rm -f "$TEST_LOG" "$ADDED_LIST"

if [ "$RESTART" != "1" ]; then
  echo "ℹ️  --no-restart — 재시작은 건너뜀 (새 코드로 돌리려면 worker.py 를 다시 시작하세요)"
  exit 0
fi

# --- 4) 기존 worker 프로세스 확인 후 안전 재시작 ----------------------------
is_alive() {
  local pid="$1" stat_line rest state
  kill -0 "$pid" 2>/dev/null || return 1
  stat_line=""
  read -r stat_line < "/proc/$pid/stat" 2>/dev/null || return 1
  rest="${stat_line##*) }"
  state="${rest%% *}"
  if [ "$state" = "Z" ]; then return 1; fi
  return 0
}

list_worker_pids() {
  local d pid cmd cwd
  for d in /proc/[0-9]*; do
    if [ ! -r "$d/cmdline" ]; then continue; fi
    pid="${d#/proc/}"
    if [ "$pid" = "$$" ]; then continue; fi
    cmd="$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null || true)"
    case "$cmd" in
      *python*worker.py*) ;;
      *) continue ;;
    esac
    case "$cmd" in
      *"$WORKER_DIR/worker.py"*) echo "$pid"; continue ;;
    esac
    cwd="$(readlink "$d/cwd" 2>/dev/null || true)"
    if [ -z "$cwd" ] || [ "$cwd" = "$WORKER_DIR" ]; then echo "$pid"; fi
  done
}

list_watchdog_pids() {
  local d pid cmd
  for d in /proc/[0-9]*; do
    if [ ! -r "$d/cmdline" ]; then continue; fi
    pid="${d#/proc/}"
    if [ "$pid" = "$$" ]; then continue; fi
    cmd="$(tr '\0' ' ' < "$d/cmdline" 2>/dev/null || true)"
    case "$cmd" in *run_watchdog.py*) echo "$pid" ;; esac
  done
}

PIDS="$(list_worker_pids | tr '\n' ' ')"
if [ -n "${PIDS// /}" ]; then
  echo "⏹  기존 worker 종료 (PID:${PIDS% })"
  for pid in $PIDS; do kill -TERM "$pid" 2>/dev/null || true; done
  waited=0
  while [ "$waited" -lt "$KILL_WAIT_SECONDS" ]; do
    alive=0
    for pid in $PIDS; do if is_alive "$pid"; then alive=1; fi; done
    if [ "$alive" = "0" ]; then break; fi
    sleep 1
    waited=$((waited + 1))
  done
  for pid in $PIDS; do
    if is_alive "$pid"; then
      echo "⚠️  PID $pid 가 ${KILL_WAIT_SECONDS}초 안에 종료되지 않아 SIGKILL"
      kill -KILL "$pid" 2>/dev/null || true
    fi
  done
else
  echo "ℹ️  실행 중인 worker.py 가 없어요 — 새로 시작합니다"
fi

WATCHDOG="$(list_watchdog_pids | tr '\n' ' ')"
if [ -n "${WATCHDOG// /}" ]; then
  echo "🛡  run_watchdog.py 감지 (PID:${WATCHDOG% }) — watchdog 가 새 worker 를 다시 띄웁니다"
  sleep 8
  RESP="$(list_worker_pids | tr '\n' ' ')"
  if [ -n "${RESP// /}" ]; then
    echo "🟢 watchdog 재기동 확인 (PID:${RESP% })"
    exit 0
  fi
  echo "⚠️  watchdog 재기동이 확인되지 않아 직접 시작합니다"
fi

cd "$WORKER_DIR" || die "워커 폴더로 이동 실패: $WORKER_DIR"
nohup python3 worker.py >> worker.log 2>&1 &
NEW_PID=$!
sleep 2
if is_alive "$NEW_PID"; then
  if command -v timeout >/dev/null 2>&1; then
    VER="$(timeout 5 python3 worker.py --version 2>/dev/null | head -n 1 || true)"
  else
    VER="$(python3 worker.py --version 2>/dev/null | head -n 1 || true)"
  fi
  echo "🟢 새 worker.py 시작 — PID $NEW_PID · ${VER:-s21-worker}"
  exit 0
fi
echo "❌ 새 worker.py 가 바로 종료됐어요 — worker.log 마지막 20줄:" >&2
tail -n 20 "$WORKER_DIR/worker.log" >&2 || true
exit 1
