# 수족관 쇼핑몰 특가 모니터링 (GitHub Actions + ginnas NAS)

## 구성
| 파일 | 위치 | 역할 |
|---|---|---|
| stores.json | GitHub 저장소 루트 + NAS | 20개 스토어 설정 (name, url, engine, enabled) |
| crawler.py | GitHub 저장소 루트 | 수집, 가격 비교, 메일 발송 |
| prices.json | GitHub 저장소 루트 (자동 갱신) | 상품별 가격, 이전 가격, 변동 이력 |
| crawl_status.json | GitHub 저장소 루트 (자동 갱신) | 스토어별 수집 상태 |
| .github/workflows/aqua_monitor.yml | GitHub 저장소 | 매일 KST 09:30 자동 실행 + 수동 실행 |
| index.html | NAS /volume1/web/aqua-monitor/ | 조회용 정적 대시보드 |
| sync_aqua.sh | NAS /volume1/web/aqua-monitor/ | GitHub → NAS JSON 동기화 |

## 1. GitHub 저장소 만들기
1. GitHub에서 새 저장소(예: aqua-monitor)를 만듭니다. 공개 저장소면 NAS가 토큰 없이 raw 주소로 받을 수 있습니다.
2. 아래 파일을 저장소 루트에 올립니다: crawler.py, stores.json, prices.json, crawl_status.json, .github/workflows/aqua_monitor.yml
3. 저장소 Settings → Actions → General → Workflow permissions 에서 "Read and write permissions" 를 선택합니다. (결과 JSON을 커밋하기 위해 필요)

## 2. GitHub Secrets (메일 알림용, 선택)
저장소 Settings → Secrets and variables → Actions → New repository secret
- GMAIL_USER : 보내는 Gmail 주소
- GMAIL_APP_PASSWORD : Google 계정 → 보안 → 2단계 인증 → 앱 비밀번호 에서 만든 16자리 비밀번호 (일반 로그인 비밀번호 아님)
- MAIL_TO : 받는 주소 (여러 개면 쉼표로 구분, 비우면 GMAIL_USER 에게 발송)

선택: Settings → Secrets and variables → Actions → Variables 탭
- SEND_ERROR_EMAIL : true 로 두면 변동이 없어도 차단/오류/상품 없음 스토어가 있을 때 메일을 보냅니다.

Secrets 가 없으면 메일은 건너뛰고 수집과 커밋은 계속됩니다.

## 3. 첫 실행
저장소 Actions 탭 → "수족관 쇼핑몰 모니터링" → Run workflow.
첫 성공 수집은 기준값으로만 저장하고 신상품으로 표시하지 않습니다. 두 번째 실행부터 가격 인하와 신상품을 판정합니다.
이후 매일 KST 09:30 에 자동 실행됩니다. (GitHub 사정으로 몇 분 늦을 수 있고, 저장소가 60일간 활동이 없으면 예약 실행이 중지될 수 있습니다.)

## 4. ginnas NAS 설정
1. 패키지 센터에서 Web Station 을 설치합니다.
2. File Station 에서 web 공유 폴더 아래 aqua-monitor 폴더를 만들고 index.html, sync_aqua.sh 를 올립니다. (기본 웹 루트가 /volume1/web)
3. Web Station → 웹 서비스 → 기본 서버(또는 새 가상 호스트)의 문서 루트가 web 인지 확인합니다.
4. sync_aqua.sh 위쪽의 GH_USER, GH_REPO, BRANCH 를 저장소에 맞게 고칩니다. 비공개 저장소면 GH_TOKEN 에 읽기 전용 토큰을 넣습니다.
5. 제어판 → 작업 스케줄러 → 생성 → 예약된 작업 → 사용자 정의 스크립트
   - 일반: 작업 이름 "aqua-monitor 동기화", 사용자 root
   - 스케줄: 매일 09:50
   - 작업 설정 → 사용자 정의 스크립트:
     sh /volume1/web/aqua-monitor/sync_aqua.sh
6. 작업을 선택하고 "실행" 을 눌러 한 번 돌린 뒤 /volume1/web/aqua-monitor/sync_aqua.log 를 확인합니다.
7. 브라우저에서 http://<NAS주소>/aqua-monitor/ 를 엽니다.

## 참고
- 그린피쉬는 신상품 목록 앞 5페이지(최대 100개), 우리동네 수족관은 최신 등록순 첫 화면 30개만 서버 HTML에 들어 있어 그 범위만 수집합니다.
- 아쿠아펫 메인에는 가격이 표시되지 않는 상품이 일부 있습니다. 가격 없이 기록되며 가격 비교에서는 빠집니다.
- 에스아쿠아 품절 상품 일부는 사이트에 1원으로 표시됩니다. 사이트 표시 그대로 저장하며 "품절" 로 표시됩니다.
