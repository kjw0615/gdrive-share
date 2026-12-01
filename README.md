# JW Studio 파일 공유 — Flask / Vercel (Synology NAS)

Synology NAS의 **공유 링크 하나**를 자료 원본으로 사용합니다. 서버가 그 링크의 File Station API로 목록을 읽고 파일을 내려받아 전달하므로, NAS는 그 공유 링크만 인터넷에서 열려 있으면 됩니다.

## 주소 구조

| 주소 | 내용 |
|---|---|
| `/` | 사이트 메인(허브) |
| `/library` | 공유 폴더 전체를 탐색·검색·선택 다운로드·업로드. 비밀번호(`PASSWORD`)를 입력해야 열립니다 |
| `/폴더이름` | 공유 폴더 **바로 아래** 폴더 중 이름이 같은 폴더만 공개 (대소문자 무시, 한글 가능) |

NAS 공유 폴더 안에 폴더를 만들면 배포 없이 곧바로 `/폴더이름` 주소가 생깁니다. (목록은 45초 정도 캐시됩니다.)
`/폴더이름` 화면에는 "폴더로 저장"(압축 없이 구조 그대로 저장, PC의 Chrome/Edge) 기능이 있습니다.

## 환경변수

| 이름 | 설명 |
|---|---|
| `NAS_SHARE_URL` | NAS 공유 링크 주소 (필수) |
| `PASSWORD` | `/library` 접속 비밀번호 (필수). 없으면 `/library`는 열리지 않습니다 |
| `NAS_USER`, `NAS_PASSWORD` | 업로드용 NAS 계정 (선택). 없으면 업로드 버튼이 숨겨집니다 |
| `NAS_UPLOAD_PATH` | 업로드 시 File Station 경로 (선택). 기본값은 공유 폴더 이름(`/공유폴더`) |

### NAS_SHARE_URL에 넣을 주소

File Station에서 공유할 폴더를 우클릭 → **공유**로 링크를 만들고, 아래 형태의 **원래 주소**를 넣습니다.

```
https://내주소.synology.me:5001/fsdownload/링크ID/공유폴더이름
https://내주소.synology.me:5001/sharing/링크ID
```

- `gofile.me/…` 짧은 주소는 지원하지 않습니다. 접속 후 주소창에 나오는 원래 주소를 쓰세요.
- 링크에 **비밀번호를 걸지 마세요**. 유효 기간은 "무제한"으로 두세요.
- 외부에서 열리는 주소(DDNS/QuickConnect 도메인)여야 합니다. `192.168.x.x` 같은 내부 주소는 Vercel에서 접근할 수 없습니다.

## 실행

```powershell
Copy-Item .env.example .env
notepad .env   # NAS_SHARE_URL= 뒤에 주소 입력
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python app.py
```

`NAS_SHARE_URL`이 비어 있으면 예시 자료로 화면만 확인할 수 있습니다. 브라우저에서 `http://127.0.0.1:8000`을 엽니다.

## Vercel 배포

Vercel 프로젝트의 **Settings → Environment Variables**에 `NAS_SHARE_URL`을 등록하고 GitHub에 push하면 배포됩니다. 이전의 `GOOGLE_API_KEY`, `DRIVE_FOLDER_URL`은 더 이상 쓰지 않으므로 지워도 됩니다.

## 업로드

업로드와 **새 폴더 만들기**는 `/library`에서만 가능합니다. 공유 링크는 읽기 전용이라 NAS 계정이 필요합니다.

1. NAS에 업로드 전용 계정을 만들고 공유 폴더에만 **읽기/쓰기** 권한을 줍니다. (2단계 인증은 꺼야 합니다.)
2. Vercel에 `NAS_USER`, `NAS_PASSWORD`를 등록하고 Redeploy합니다.
3. 공유 링크의 폴더 이름과 File Station의 실제 경로가 다르면 `NAS_UPLOAD_PATH`(예: `/공유폴더` 또는 `/home/공유`)를 지정합니다.

Vercel 요청 크기 제한 때문에 파일 하나당 **4MB까지** 업로드할 수 있고, 같은 이름의 파일은 덮어쓰지 않고 거절합니다.

## 제한 사항

- 파일은 Vercel 서버를 거쳐 전달됩니다. Vercel 함수 제한(60초)보다 오래 걸리는 아주 큰 파일은 중간에 끊길 수 있습니다.
- 공유 링크가 유효해야 합니다. 링크를 삭제하거나 NAS가 꺼져 있으면 목록이 나오지 않습니다.
- `desktop.ini`, `Thumbs.db`, `@eaDir`, `#recycle` 같은 시스템 항목은 숨겨집니다.
