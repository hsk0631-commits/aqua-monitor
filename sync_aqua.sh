#!/bin/sh
# sync_aqua.sh - GitHub 저장소의 JSON 3종을 ginnas NAS 웹 폴더로 동기화
# Synology DSM 작업 스케줄러에서 실행합니다.
# 사용법: sh /volume1/web/aqua-monitor/sync_aqua.sh

# ----- 설정 (여기만 바꾸면 됩니다) -----
GH_USER="hsk0631-commits"
GH_REPO="aqua-monitor"
BRANCH="main"
DEST="/volume1/web/aqua-monitor"
# 비공개 저장소일 때만 입력 (GitHub Fine-grained token, 해당 저장소 Contents: Read-only)
# 환경 변수 GH_TOKEN 으로 넘겨도 됩니다.
: "${GH_TOKEN:=}"
# ---------------------------------------

LOG="$DEST/sync_aqua.log"
FILES="prices.json crawl_status.json stores.json"

mkdir -p "$DEST" 2>/dev/null

log() {
  echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" >> "$LOG"
}

# 로그가 너무 커지면 최근 500줄만 남김
if [ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 2000 ]; then
  tail -n 500 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi

valid_json() {
  # 비어 있지 않고 '{' 또는 '[' 로 시작하는지 확인 (오류 페이지/404 방지)
  [ -s "$1" ] || return 1
  first=$(tr -d ' \t\r\n' < "$1" | cut -c1)
  [ "$first" = "{" ] || [ "$first" = "[" ] || return 1
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import json,sys; json.load(open(sys.argv[1], encoding="utf-8"))' "$1" >/dev/null 2>&1 || return 1
  fi
  return 0
}

download() {
  url="$1"
  out="$2"
  if command -v curl >/dev/null 2>&1; then
    if [ -n "$GH_TOKEN" ]; then
      curl -fsSL --connect-timeout 25 --max-time 120 \
        -H "Authorization: token $GH_TOKEN" \
        -H "Accept: application/vnd.github.raw" \
        -H "Cache-Control: no-cache" \
        -o "$out" "$url"
    else
      curl -fsSL --connect-timeout 25 --max-time 120 -H "Cache-Control: no-cache" -o "$out" "$url"
    fi
    return $?
  elif command -v wget >/dev/null 2>&1; then
    if [ -n "$GH_TOKEN" ]; then
      wget -q -T 60 -O "$out" --header="Authorization: token $GH_TOKEN" --header="Accept: application/vnd.github.raw" "$url"
    else
      wget -q -T 60 -O "$out" "$url"
    fi
    return $?
  fi
  log "오류: curl 과 wget 이 모두 없습니다."
  return 2
}

FAIL=0
for f in $FILES; do
  if [ -n "$GH_TOKEN" ]; then
    # 비공개 저장소: GitHub API contents 주소 사용
    URL="https://api.github.com/repos/$GH_USER/$GH_REPO/contents/$f?ref=$BRANCH"
  else
    URL="https://raw.githubusercontent.com/$GH_USER/$GH_REPO/$BRANCH/$f"
  fi
  TMP="$DEST/.$f.download.$$"
  if download "$URL" "$TMP"; then
    if valid_json "$TMP"; then
      mv -f "$TMP" "$DEST/$f"
      chmod 644 "$DEST/$f"
      log "성공: $f 갱신 ($(wc -c < "$DEST/$f") bytes)"
    else
      rm -f "$TMP"
      log "실패: $f 내용이 올바른 JSON 이 아님 (기존 파일 유지)"
      FAIL=1
    fi
  else
    rm -f "$TMP"
    log "실패: $f 다운로드 오류 (기존 파일 유지)"
    FAIL=1
  fi
done

if [ "$FAIL" -eq 0 ]; then
  log "동기화 완료"
else
  log "동기화 일부 실패"
fi
exit "$FAIL"
