# LLM으로 SSHIFT 새로 구축하기

[English](llm-setup.md) · 한국어

사용자가 설치를 요청하면 이 문서를 기준으로 해당 환경에 맞는 명령과 성공 확인 방법을
함께 안내한다. 저장소를 읽을 수 없는 LLM에는 README와 이 문서를 전달해도 된다.

> 이 저장소의 SSHIFT를 처음 설치하고 싶어. README와 `docs/llm-setup.ko.md`를 읽고,
> 내 OS와 원하는 사용 방식에 맞는 설치 명령, 필요한 SSH 설정, 첫 연결 확인 방법을
> 단계별로 안내해 줘. 선택에 필요한 정보가 빠져 있으면 먼저 확인해 줘.

## 설치 위치와 방식 정하기

- PC 한 대에서 원격 파일을 관리하려면 **로컬 모드**를 안내한다. SSHIFT는 브라우저를
  여는 PC에서 실행하며, OCI 등 파일 대상 서버에는 SSH와 SFTP만 필요하다.
- 여러 사용자가 브라우저에서 로그인해 사용하려면 **hosted 모드**를 안내한다.
  앱 서버와 파일 대상 서버의 역할을 구분한다. 앱 서버에 도메인, HTTPS 프록시,
  Resend 발송 설정, 영구 저장소가 필요하다.
- OS와 버전, 셸, Python 및 OpenSSH 준비 상태를 확인한다. 대상의 SSH 별칭 또는
  호스트와 사용자, 비표준 포트 사용 여부, 접속 경로와 원격 폴더는 단계에 맞춰 확인한다.
  hosted를 선택한 경우에만 도메인, 프록시 종류, 메일 발송 준비 여부를 추가로 묻는다.
- 개인 키, 암호, API 키, OTP를 채팅에 붙여 넣도록 요청하지 않는다. 기존 클라우드
  자격 증명과 설정을 재사용하는 단계는 기존 연결과 작업 범위를 먼저 확인한다.

## 로컬 모드

1. Linux 셸에서 `python3.12 --version`, `ssh -V`, `git --version`을 확인한다.
   Python 3.12 이상을 사용한다. 다른 버전의 Python을 선택했다면 아래 실행 파일
   이름을 해당 버전에 맞춘다. OS별 설치 명령은 사용자 배포판에서 확인한 뒤 안내한다.
2. 접근 권한이 있는 SSHIFT 저장소를 내려받고 루트에서 다음을 실행한다.

   ```sh
   python3.12 -m venv .venv
   .venv/bin/python -m pip install .
   .venv/bin/sshift --mode local --port 8765
   ```

3. 같은 PC에서 `http://127.0.0.1:8765`를 연다. 접속이 안 되면 시작 로그와
   포트 충돌을 확인한다. 필요하면 다른 포트로 실행하고 브라우저 주소도 맞춘다.
4. 같은 OS 사용자로 기존 SSH 연결이 동작하는지 확인한다. 비표준 포트나 중계
   설정은 기존 OpenSSH 호스트 별칭에 둔다. 새 호스트 키는 운영자가 제공한 지문 등
   신뢰할 수 있는 경로로 확인한 뒤 등록한다. 키가 바뀌었다면 변경 사유부터 확인한다.
5. 앱에서 SSH 별칭 또는 `user@host`와 원격 폴더의 절대 경로를 입력하고
   **연결 진단 → 파일 탐색**을 진행한다. 먼저 목록 조회와 테스트 파일 다운로드를
   확인한다. 쓰기 검증이 필요하면 승인된 테스트 폴더에서 새 파일을 사용한다.
6. 암호화된 연결 파일을 사용하려면 같은 로컬 앱의 `/vault`를 연다. `.sshift` 파일은
   안전한 위치에 보관한다. 파일 열기 암호는 복구할 수 없다.

## Hosted 모드

Linux 앱 서버에 전용 서비스 사용자를 두고 위와 같은 방식으로 설치한다. 서비스 사용자만
읽고 쓸 수 있는 상태 디렉터리와 서비스 계정 또는 관리자만 읽을 수 있는 환경 파일을
저장소 밖에 준비한다. 한 인스턴스에서 실행하고 앱은 루프백에 둔다. SSH 대상 서버의
방화벽은 앱 서버에서 오는 승인된 SSH 연결만 허용하도록 구성할 수 있다.

[WebSettings](../src/sshift/web_settings.py)의 변수는 다음과 같다. 주소와 경로는
예시다. 비밀값은 설치 호스트에서 생성하거나 발급받아 환경 파일에 직접 저장한다.

| 변수 | 값 |
|---|---|
| `SSHIFT_STATE_DIR` | 서비스 사용자가 읽고 쓸 수 있는 저장소 외부 절대 경로 |
| `SSHIFT_PUBLIC_ORIGIN` | 브라우저에서 접속할 HTTPS origin. 경로와 끝 슬래시 없이 기본 HTTPS 포트를 사용 |
| `SSHIFT_ADMIN_EMAIL` | 최초 관리자 이메일. 해당 주소로 가입하고 OTP를 검증 |
| `SSHIFT_AUTH_SECRET` | 설치별 무작위 인증 비밀값. 최소 32바이트 |
| `SSHIFT_CREDENTIAL_KEY` | 설치별 Fernet 키 |
| `SSHIFT_RESEND_API_KEY` | 발송 도메인 사용이 허용된 Resend API 키 |
| `SSHIFT_EMAIL_FROM` | Resend에서 확인한 도메인의 발신 이메일 |
| `SSHIFT_PROXY_MODE` | 로컬 역방향 프록시가 방문자 IP를 설정할 때 `forwarded`. 검증된 Cloudflare 연결 구성은 `cloudflare` |
| `SSHIFT_SSH_ALLOWED_PRIVATE_IPS` | 사설 SSH 대상이 필요한 경우에만 승인된 개별 사설 IP를 쉼표로 구분해 지정 |

인증 비밀값과 Fernet 키를 만들 때는 설치된 가상 환경의 Python을 사용한다. 아래
예시는 각각을 임시 파일에 생성하므로 화면에 값을 출력하지 않는다. 소유자만 접근할
수 있는 **저장소 외부** 설정 디렉터리에서, `sshift_python` 값을 설치 경로의
`.venv/bin/python` 절대 경로로 바꾼 후 실행한다.

```sh
umask 077
set -C
sshift_python=/path/to/sshift/.venv/bin/python
"$sshift_python" -c 'import secrets; print(secrets.token_urlsafe(48))' > auth-secret
"$sshift_python" -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())' > credential-key
```

값을 서비스 환경에 옮긴 뒤 중복 사본도 같은 수준으로 보호한다. 기존 인스턴스 복구나
이전에서는 새 키를 만들기 전에 기존 상태와 키가 함께 보존돼 있는지 확인한다.

1. 서비스 관리자에서 전용 사용자, 작업 경로, 보호된 환경 파일, 실행 명령
   `.venv/bin/sshift --mode hosted --port 8766`을 설정한다. 패키지와 상태를
   백업할 위치를 정한다. 배포판별 서비스 유닛과 자동 재시작 설정은 해당 시스템에
   맞춰 안내한다.
2. 같은 호스트의 HTTPS 프록시에서 앱으로 연결한다. 예를 들어 Nginx를 직접 인터넷
   앞에 두고 `forwarded` 모드를 쓸 때 HTTPS 서버 블록의 기본 라우팅은 아래와 같다.
   인증서, DNS, HTTP → HTTPS 리다이렉트는 대상 도메인에 맞게 별도로 설정한다.

   ```nginx
   # http 컨텍스트
   map $http_upgrade $sshift_connection_upgrade {
       default upgrade;
       ''      close;
   }

   # TLS가 구성된 server 블록 내부
   location / {
       proxy_pass http://127.0.0.1:8766;
       proxy_http_version 1.1;
       proxy_set_header Host sshift.example.com;
       proxy_set_header X-Forwarded-Proto https;
       proxy_set_header X-Forwarded-For $remote_addr;
       proxy_set_header Upgrade $http_upgrade;
       proxy_set_header Connection $sshift_connection_upgrade;
   }
   ```

   `Host`는 설정한 origin의 호스트로 바꾸고 인증서가 이를 포함하는지 확인한다.
   방문자가 보낸 IP 헤더를 이어 붙이지 않는다. Cloudflare 구성에서는 신뢰된 ingress를
   통해서만 단일 `CF-Connecting-IP` 값이 전달되도록 한다. 큰 파일 전송을 허용할 경우
   프록시의 요청 크기, 버퍼링, 시간 제한을 필요한 범위에 맞춘다.
3. 실제 도메인으로 `https://sshift.example.com/api/health`에 접속한다. 예시 주소는
   바꿔 사용한다. 브라우저에서 관리자 가입 → OTP 도착 → 로그인 → 사이트 등록 →
   목록 조회 순서로 확인한다. 파일 접근을 허용한 원격 계정과 신뢰할 수 있는 서버
   공개 호스트 키를 사용한다. 브라우저 터미널이 필요한 경우 WebSocket 연결도 확인한다.
4. 재시작 뒤 상태가 보존되는지 확인한다. DB를 안전한 방식으로 백업하고 인증 및
   암호화 키를 보호된 위치에 함께 보존한다. 앱의 관리자 재시작 기능에는 별도 운영
   연동이 필요하다. 일반 설치의 재시작은 서비스 관리자로 처리한다.

## 문제 해결

| 증상 | 확인할 곳 |
|---|---|
| 설치 실패 | 실행 중인 Python 버전과 가상 환경, 처음 실패한 패키지와 오류 메시지 |
| SSH 시간 초과 | 접속 출발점, 대상 포트, OCI 보안 목록·NSG, 라우팅 및 원격 방화벽 |
| SSH 인증 또는 호스트 키 오류 | 로컬 OpenSSH 설정과 agent 또는 hosted 사이트 키, 신뢰 경로로 확인한 서버 지문 |
| 목록 조회 실패 | SFTP 활성 여부, 원격 폴더 절대 경로, 심볼릭 링크와 계정 권한 |
| 목록은 열리는데 쓰기 실패 | 원격 계정의 쓰기 권한과 SSHIFT의 해당 폴더 편집 권한 |
| hosted 403 또는 502 | origin과 프록시 Host 일치, 전달 프로토콜과 프록시 모드, 루프백 앱의 실행 상태 |
| OTP가 도착하지 않음 | Resend 발송 도메인 검증, 발신 주소와 키 권한, 수신함과 발송 상태 |
| hosted 전송 또는 터미널 중단 | 프록시의 요청 크기 및 시간 제한, WebSocket Upgrade 전달 여부 |

로그를 공유할 때 비밀값, 실제 호스트 주소와 원격 경로는 가린다. 진행 상황은
설치 완료, 웹 앱 접속, SSH 연결 검증을 각각 구분해서 전달한다.
