# 멀티 사용자 GUI 채팅

`multi_server.cc` 스켈레톤에서 출발한 Discord형 TCP 채팅 프로그램이다. C++ 서버는 여러
사용자와 채팅방을 관리하고 SQLite에 계정·방·메시지를 저장한다. Python/Tkinter 클라이언트는
게스트 또는 계정으로 접속하며 텍스트, 사진, 스티커, 날씨 카드를 주고받는다.

## 요구 사항

| 구성 요소 | 요구 사항 |
|---|---|
| 서버 | Linux/WSL, C++17 컴파일러, Make, SQLite3 개발 파일, OpenSSL 개발 파일 |
| 클라이언트 | Python 3.10 이상, Tk 8.6 이상, Pillow 10.0 이상 권장 |
| 네트워크 | TCP 또는 TLS 1.2 이상, 기본 포트 `9000` |

Python 패키지는 [`requirements.txt`](requirements.txt)에서 관리한다. Tkinter는 Python
패키지가 아니라 운영체제 패키지이므로 Linux에서는 별도로 설치해야 한다.

## 구현된 기능

- 다중 클라이언트·다중 채팅방, 공개방/비밀번호방, 방장 권한
- 계정 가입/로그인 및 기존 게스트 접속
- 계정 비밀번호의 무작위 솔트 PBKDF2-HMAC-SHA256 해시 저장
- SQLite에 계정, 프로필, 방, 방별 최근 메시지 영구 저장
- 텍스트·PNG/GIF 사진·무한 반복 GIF·이모지 스티커·Open-Meteo 현재 날씨 공유
- 사용자 프로필 이름·이미지·상태와 채팅방 이름·이미지 변경
- 서버 메시지 ID/ACK, JST(UTC+9) 시각, 날짜 구분선, HTTP(S) 링크 확인
- 창 위치 복원과 서버에 전송하지 않는 로컬 자동 저장 메모
- 선택적 TLS 1.2 이상 전송 암호화와 인증서 검증
- UTF-8/NFC/Base64 한글 전송, 패킷/필드 크기 및 Base64 입력 검사

현재 프로토콜 버전은 `3`이다. 서버와 클라이언트를 반드시 같은 작업 폴더의 최신 코드로
다시 빌드·실행해야 한다.

## 1. Ubuntu/WSL 서버 준비

```bash
sudo apt update
sudo apt install g++ make libsqlite3-dev libssl-dev openssl
```

빌드한다. `make -B`는 파일 시간과 관계없이 강제로 다시 컴파일한다.

```bash
cd ~/cn_project
make -B
```

암호화 없이 로컬 실습용으로 실행하려면 다음과 같다. 데이터베이스 파일을 생략하면 현재
폴더의 `chat.db`를 사용한다.

```bash
./multi_server 9000 --db chat.db
```

정상적인 첫 출력은 다음과 비슷하다.

```text
Chat server protocol=3 database=chat.db transport=tcp listening on 0.0.0.0:9000
```

`chat.db`, `chat.db-wal`, `chat.db-shm`은 SQLite가 관리하는 파일이다. 서버 실행 중 DB 파일을
직접 편집하거나 일부만 복사하지 않는다. 백업할 때는 서버를 종료한 뒤 세 파일을 함께
취급하거나 SQLite 백업 기능을 사용한다.

## 2. 클라이언트 실행과 계정

Python 3.10 이상과 Tkinter를 사용한다. 일반 기능은 외부 Python 패키지 없이 동작하지만,
최적화된 애니메이션 GIF의 부분 프레임·투명도·disposal 합성과 깜빡임 방지를 위해 Pillow를
권장한다. `requirements.txt`를 설치하면 해당 기능이 활성화되고, Pillow가 없으면 Tkinter
기본 GIF 처리 방식으로 자동 전환된다.

Ubuntu/Debian에서는 가상환경 사용을 권장한다.

```bash
sudo apt install python3-tk python3-venv
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python chat_client.py
```

배포판 패키지만 사용하려면 다음과 같이 설치할 수도 있다.

```bash
sudo apt install python3-tk python3-pil python3-pil.imagetk
python3 chat_client.py
```

Windows PowerShell에서는 다음과 같다. 활성화 스크립트를 사용하지 않아 실행 정책의 영향을
받지 않도록 가상환경의 Python을 직접 호출한다.

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe chat_client.py
```

이미 Pillow가 설치된 시스템 Python을 사용한다면 다음 명령만으로도 실행할 수 있다.

```powershell
py chat_client.py
```

연결 창의 접속 방식은 다음 세 가지다.

- `게스트 접속`: 프로필 이름만 사용하며 서버 재시작 뒤 동일 인물임을 증명하지 않는다.
- `새 계정 가입`: 계정 아이디/비밀번호와 최초 프로필을 저장한다.
- `계정 로그인`: 저장된 프로필과 방 소유권을 불러온다. 동일 계정의 중복 접속은 거절한다.

명령행 계정 가입 예시는 다음과 같다. `--password` 값은 로컬 프로세스 목록에 보일 수 있으므로
일반 사용 시에는 GUI 입력을 권장한다.

```bash
python3 chat_client.py --host 127.0.0.1 --port 9000 \
  --name 사용자1 --username user1 --password "8자 이상의 비밀번호" \
  --register --no-dialog
```

다음 접속부터는 `--register`만 제외한다.

## 3. 사진·스티커·날씨 공유

입력창 왼쪽 `＋` 메뉴에서 사용할 수 있다.

- 사진: PNG/GIF, 최대 700KB. Pillow가 설치되어 있으면 애니메이션 GIF의 부분 프레임과
  투명도를 완성된 RGBA 프레임으로 처음 한 번만 합성한다. 이후 하나의 Tk 이미지에 캐시된
  픽셀을 갱신해 원본 프레임 지연 시간에 맞춰 반복 재생하며 서버 기록과 함께 SQLite에 저장된다.
- 스티커: 내장 이모지 팔레트에서 선택한다.
- 날씨: 지역 이름을 입력하면 Open-Meteo 지명 검색과 현재 날씨 API를 백그라운드에서 호출한
  뒤 카드로 전송한다. API 키는 필요하지 않지만 클라이언트의 외부 HTTPS 접속이 필요하다.

날씨 조회 시 입력한 지역 이름과 선택된 위치 좌표가 Open-Meteo로 전송된다. 외부 API의
이용 가능 여부와 이용 조건은 [Open-Meteo 문서](https://open-meteo.com/en/docs)를 따른다.

## 4. TLS 사용

로컬 개발용 자체 서명 인증서를 WSL에서 만들 수 있다.

```bash
openssl req -x509 -newkey rsa:2048 -sha256 -nodes \
  -keyout server-key.pem -out server-cert.pem -days 365 \
  -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
```

TLS 서버를 실행한다.

```bash
./multi_server 9000 --db chat.db --tls server-cert.pem server-key.pem
```

첫 출력의 `transport=tls`를 확인한다. 자체 서명 인증서를 빠르게 시험할 때는 GUI에서
`TLS 암호화`와 `자체 서명 인증서 허용`을 함께 선택한다. 이 옵션은 서버 신원을 검증하지
않으므로 개발 환경에서만 사용한다.

검증까지 수행하려면 `server-cert.pem`을 안전하게 클라이언트 PC로 전달하고 다음처럼 실행한다.

```bash
python3 chat_client.py --host localhost --port 9000 --tls \
  --ca-file server-cert.pem --name 사용자1 --no-dialog
```

서버가 일반 TCP이면 클라이언트도 TLS를 끄고, 서버가 TLS이면 클라이언트도 TLS를 켜야 한다.

## 5. Linux 한글 표시와 입력

Ubuntu/Debian 계열에서는 다음 패키지를 설치한다.

```bash
sudo apt install python3-tk fonts-noto-cjk ibus-hangul
fc-cache -fv
```

글꼴 인식은 `fc-list :lang=ko family`로 확인한다. 패키지 설치 후 Ubuntu 설정의 입력 소스에
`한국어 (Hangul)`을 추가하고 다시 로그인한다.

WSLg/X11에서 입력기가 자동 시작되지 않는 경우 새 D-Bus 세션 안에서 실행한다.

```bash
dbus-run-session -- bash
export XMODIFIERS=@im=ibus
export GTK_IM_MODULE=ibus
export QT_IM_MODULE=ibus
ibus-daemon -drx
sleep 2
ibus engine hangul
python3 chat_client.py
```

`Execute setxkbmap failed`가 나오면 `sudo apt install dbus-x11 x11-xkb-utils`를 추가한다.
Tk에서 한글 붙여넣기는 되지만 조합 입력만 안 되면 서버는 WSL에서 실행하고 GUI 클라이언트는
Windows Python으로 실행하는 방식이 가장 안정적이다.

## 6. 버전 오류와 재빌드

클라이언트가 `서버=2, 클라이언트=3`처럼 표시하면 WSL 서버 바이너리가 이전 버전이다.

```bash
cd ~/cn_project
grep -n "PROTOCOL_VERSION" multi_server.cc
make -B
strings ./multi_server | grep -F "Chat server protocol="
./multi_server 9000 --db chat.db
```

소스에는 버전 3이 있는데 실행 출력은 이전 버전이면 새 이름으로 직접 컴파일해 비교한다.

```bash
g++ -std=c++17 -O2 -Wall -Wextra -Wpedantic -pthread \
  multi_server.cc storage.cc -o multi_server_v3 \
  -lsqlite3 -lssl -lcrypto
./multi_server_v3 9000 --db chat.db
```

## 7. 테스트

GUI 없이 한글/Base64, TCP 프레이밍, 프로토콜 버전, 계정 가입 패킷, 로컬 저장, 날씨 카드
형식을 검사한다.

```bash
python3 -m unittest -v test_protocol.py
```

네이티브 서버는 WSL에서 `make -B`로 경고 없이 빌드되는지 확인한다. 이후 클라이언트 두 개로
방 분리, 계정 재로그인, 사진/스티커, 서버 재시작 후 기록 복원, TLS 접속을 순서대로 확인한다.

빌드된 서버의 계정 가입→방/스티커 저장→서버 재시작→로그인/기록 복원을 임시 DB로 자동
검사하려면 다음을 실행한다.

```bash
python3 test_server_integration.py ./multi_server
```

## 현재 제한과 보안 참고

- 방마다 SQLite에는 최대 1,000개 메시지를 유지하고 입장 시 최근 100개를 전송한다.
- 계정 비밀번호는 솔트 PBKDF2 해시로 저장하지만, 방 비밀번호는 아직 Base64 문자열 형태다.
- 일반 TCP 모드는 암호화되지 않는다. 신뢰할 수 없는 네트워크에서는 TLS를 사용한다.
- `--insecure`/자체 서명 허용은 중간자 공격을 막지 못하므로 개발용이다.
- 이미지 메시지를 DB에 직접 저장하므로 사진을 많이 보내면 `chat.db`가 빠르게 커질 수 있다.
- CPU/메모리 사용량을 제한하기 위해 한 채팅방에서 동시에 재생하는 GIF는 최대 8개이며,
  디코딩된 프레임 캐시는 GIF당 최대 32MiB, 전체 최대 96MiB다. 한도를 넘는 GIF는 첫 프레임만
  표시한다. 방을 바꾸거나 프로그램을 종료하면 관련 타이머와 프레임 캐시가 함께 해제된다.
- 날씨는 외부 서비스 상태와 네트워크 연결에 영향을 받는다.

## 파일 구성

- `multi_server.cc`: 방/접속/프로토콜/TLS를 담당하는 C++17 서버
- `storage.hpp`, `storage.cc`: SQLite 계정·방·메시지 저장 및 PBKDF2 인증
- `chat_client.py`: Discord형 Tkinter GUI와 미디어/날씨 클라이언트
- `requirements.txt`: 부드러운 GIF 합성을 위한 Python 의존성
- `PROTOCOL.md`: 프로토콜 3 명세
- `Makefile`: SQLite/OpenSSL 링크를 포함한 서버 빌드
- `test_protocol.py`: GUI 없는 Python 회귀 검사
- `test_server_integration.py`: 컴파일된 서버와 SQLite 재시작 통합 검사
- `채팅 프로그램 전체 개발 계획안.docx`: 기능 확장 계획 원본
